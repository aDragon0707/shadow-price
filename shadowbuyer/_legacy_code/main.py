"""
FastAPI orchestrator — scan scheduling, report endpoints, GLM-4.7 analysis.
"""

import asyncio
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv
from fastapi import BackgroundTasks, FastAPI
from neo4j import AsyncDriver
from openai import AsyncOpenAI

from app.analyzer import (
    calculate_spi,
    extract_snapshot_from_html,
    get_eta_gap,
    get_legislative_evidence,
    get_restock_priority,
    get_spi_time_series,
    verify_warehouse_isolation,
)
from app.models import (
    CREATE_SNAPSHOT,
    LINK_ZIP_TO_WAREHOUSE,
    PRICE_HISTORY_STATS,
    UPSERT_PRODUCT,
    UPSERT_WAREHOUSE,
    UPSERT_ZIPCODE,
    get_driver,
    init_schema,
)
from app.products import PRODUCTS, ZIP_CODES
from app.scraper import BrightDataScraper, ProductSnapshot

load_dotenv()


# ── GLM-4.7 client (for policy report endpoints) ─────────────────────────────

def _get_llm_client() -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=os.environ["ZHIPU_API_KEY"],
        base_url="https://open.bigmodel.cn/api/paas/v4/",
    )


def _strip_think_tags(text: str) -> str:
    return re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()


async def _llm_analyze(prompt: str) -> dict:
    client = _get_llm_client()
    model = os.environ.get("GLM_MODEL", "glm-4.7")

    response = await client.chat.completions.create(
        model=model,
        messages=[
            {
                "role": "system",
                "content": (
                    "You are a public policy analyst specializing in algorithmic pricing discrimination. "
                    "Always respond with valid JSON only — no markdown fences, no extra text."
                ),
            },
            {"role": "user", "content": prompt},
        ],
        temperature=0,
        max_tokens=1200,
    )

    raw = response.choices[0].message.content or ""
    clean = _strip_think_tags(raw)
    clean = re.sub(r"^```(?:json)?\s*", "", clean)
    clean = re.sub(r"\s*```$", "", clean)

    try:
        return json.loads(clean)
    except json.JSONDecodeError:
        return {"raw_response": clean, "parse_error": "LLM did not return valid JSON"}


# ── App state ────────────────────────────────────────────────────────────────

driver: AsyncDriver | None = None
scheduler = AsyncIOScheduler()
scraper = BrightDataScraper()
_scan_lock = asyncio.Lock()  # prevents concurrent full scans


@asynccontextmanager
async def lifespan(app: FastAPI):
    global driver
    await scraper.start()
    driver = get_driver()
    await init_schema(driver)
    await _seed_static_nodes()

    scheduler.add_job(
        _run_full_scan,
        trigger="interval",
        hours=4,
        id="full_scan",
        replace_existing=True,
    )
    scheduler.start()
    yield
    scheduler.shutdown()
    await scraper.stop()
    await driver.close()


app = FastAPI(
    title="Shadow Price Monitor",
    description="Algorithmic bias detection — Bay Area zip code pricing equity",
    lifespan=lifespan,
)


# ── Seed static graph nodes ──────────────────────────────────────────────────

async def _seed_static_nodes() -> None:
    async with driver.session() as session:
        for zip_code, meta in ZIP_CODES.items():
            await session.run(UPSERT_ZIPCODE, zip=zip_code, **meta)
        for p in PRODUCTS:
            await session.run(
                UPSERT_PRODUCT,
                asin=p.asin,
                name=p.name,
                category=p.category,
                policy_priority=p.policy_priority,
            )


# ── Core scan logic ──────────────────────────────────────────────────────────

async def _scan_product(asin: str, scan_id: str) -> tuple[list, list]:
    log = logging.getLogger(__name__)
    zip_list = list(ZIP_CODES.keys())

    # ── Coordinator: fetch (errors are non-fatal) ────────────────────────────
    try:
        raw_fetches = await scraper.fetch_all_zips(asin, zip_list, scan_id)
    except Exception as exc:
        log.error("fetch_all_zips failed asin=%s scan=%s: %s", asin, scan_id, exc)
        return [], []

    snapshots: list[ProductSnapshot] = []

    for fetch in raw_fetches:
        # ── Reviewer: propagate fetch-level errors without GLM call ─────────
        if fetch.error:
            log.warning("fetch error asin=%s zip=%s: %s", asin, fetch.zip_code, fetch.error)
            snapshots.append(ProductSnapshot(
                asin=fetch.asin, zip_code=fetch.zip_code,
                scan_id=fetch.scan_id, timestamp=fetch.timestamp,
                error=fetch.error,
            ))
            continue

        # ── Reviewer: Pre-LLM HTML audit — zip must be visible in DOM ───────
        if fetch.zip_code not in fetch.html:
            msg = "ZipCode Verification Failed"
            log.warning("%s asin=%s zip=%s", msg, asin, fetch.zip_code)
            fetch.error = msg
            snapshots.append(ProductSnapshot(
                asin=fetch.asin, zip_code=fetch.zip_code,
                scan_id=fetch.scan_id, timestamp=fetch.timestamp,
                error=msg,
            ))
            continue

        # ── Executor: GLM extraction ─────────────────────────────────────────
        try:
            snap = await extract_snapshot_from_html(
                html=fetch.html,
                asin=fetch.asin,
                zip_code=fetch.zip_code,
                scan_id=fetch.scan_id,
                timestamp=fetch.timestamp,
                verified_ip=fetch.verified_ip,
                request_id=fetch.request_id,
            )
        except Exception as exc:
            log.error("extract failed asin=%s zip=%s: %s", asin, fetch.zip_code, exc)
            snapshots.append(ProductSnapshot(
                asin=fetch.asin, zip_code=fetch.zip_code,
                scan_id=fetch.scan_id, timestamp=fetch.timestamp,
                error=f"extract_error: {exc}",
            ))
            continue

        snapshots.append(snap)

    # ── Reviewer: warehouse isolation (best-effort, non-fatal) ───────────────
    try:
        low_snaps  = [s for s in snapshots if s.zip_code == "94601"]
        high_snaps = [s for s in snapshots if s.zip_code == "94704"]
        isolation  = await verify_warehouse_isolation(low_snaps, high_snaps)
    except Exception as exc:
        log.error("warehouse isolation failed asin=%s: %s", asin, exc)
        isolation = []

    # ── Anomaly gate: query stats + retry outside Neo4j session ─────────────
    # Keeps the session open only for fast writes, not 60s+ network calls.
    write_queue: list[tuple] = []

    for snap in snapshots:
        if snap.error or snap.price is None:
            log.debug("skipping impure snapshot asin=%s zip=%s error=%s price=%s",
                      snap.asin, snap.zip_code, snap.error, snap.price)
            continue

        # Query stats in a short-lived session
        try:
            async with driver.session() as stats_session:
                stats_result = await stats_session.run(
                    PRICE_HISTORY_STATS, asin=snap.asin, zip=snap.zip_code
                )
                stats = await stats_result.single()
            n     = stats["n"]     if stats else 0
            mu    = stats["mu"]    if stats else None
            sigma = stats["sigma"] if stats else None
        except Exception as exc:
            log.warning("history stats query failed asin=%s zip=%s: %s", snap.asin, snap.zip_code, exc)
            n, mu, sigma = 0, None, None

        is_preliminary = n < 5
        is_outlier     = False

        if not is_preliminary and mu is not None and sigma is not None and sigma > 0:
            if snap.price > mu + 2 * sigma:
                log.warning(
                    "ANOMALY asin=%s zip=%s price=%.2f mu=%.2f sigma=%.2f — retrying with new proxy",
                    snap.asin, snap.zip_code, snap.price, mu, sigma,
                )
                retry_fetch = await scraper.fetch_one(snap.asin, snap.zip_code, snap.scan_id)
                if not retry_fetch.error and snap.zip_code in retry_fetch.html:
                    retry_snap = await extract_snapshot_from_html(
                        html=retry_fetch.html,
                        asin=snap.asin,
                        zip_code=snap.zip_code,
                        scan_id=snap.scan_id,
                        timestamp=snap.timestamp,
                        verified_ip=retry_fetch.verified_ip,
                        request_id=retry_fetch.request_id,
                    )
                    if retry_snap.price is not None and not retry_snap.error:
                        if retry_snap.price <= mu + 2 * sigma:
                            log.info("retry cleared anomaly asin=%s zip=%s new_price=%.2f",
                                     snap.asin, snap.zip_code, retry_snap.price)
                            snap = retry_snap
                        else:
                            log.warning("retry persists as outlier asin=%s zip=%s price=%.2f",
                                        snap.asin, snap.zip_code, retry_snap.price)
                            is_outlier = True
                    else:
                        is_outlier = True
                else:
                    log.warning("retry fetch failed asin=%s zip=%s: %s",
                                snap.asin, snap.zip_code, retry_fetch.error)
                    is_outlier = True

        write_queue.append((snap, is_preliminary, is_outlier, n))

    # ── Graph write: short-lived session, pure writes only ───────────────────
    async with driver.session() as session:
        for snap, is_preliminary, is_outlier, n in write_queue:
            if is_outlier:
                log.warning("OUTLIER BLOCKED from SPI index asin=%s zip=%s source=scalper_check",
                            snap.asin, snap.zip_code)
                try:
                    await session.run(
                        CREATE_SNAPSHOT,
                        zip=snap.zip_code,
                        asin=snap.asin,
                        price=snap.price,
                        offer_type="OUTLIER",
                        seller_name=snap.seller_name,
                        eta=snap.eta,
                        availability=snap.availability,
                        is_prime=snap.is_prime,
                        unit_price=snap.unit_price,
                        warehouse_indicator=snap.warehouse_indicator,
                        timestamp=snap.timestamp,
                        scan_id=f"outlier_{snap.scan_id}",
                    )
                except Exception as exc:
                    log.error("outlier write failed asin=%s zip=%s: %s", snap.asin, snap.zip_code, exc)
                continue

            try:
                if snap.warehouse_indicator:
                    await session.run(UPSERT_WAREHOUSE, indicator=snap.warehouse_indicator[:120])
                    await session.run(
                        LINK_ZIP_TO_WAREHOUSE,
                        zip=snap.zip_code,
                        indicator=snap.warehouse_indicator[:120],
                    )
                effective_scan_id = f"preliminary_{snap.scan_id}" if is_preliminary else snap.scan_id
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
                    scan_id=effective_scan_id,
                )
                if is_preliminary:
                    log.info("preliminary write (n=%d < 5) asin=%s zip=%s", n, snap.asin, snap.zip_code)
            except Exception as exc:
                log.error("neo4j write failed asin=%s zip=%s: %s", snap.asin, snap.zip_code, exc)

    return snapshots, isolation


async def _run_full_scan() -> str:
    log = logging.getLogger(__name__)

    if _scan_lock.locked():
        log.warning("scan already in progress — skipping")
        return ""

    async with _scan_lock:
        scan_id = str(uuid.uuid4())
        for product in PRODUCTS:
            try:
                await _scan_product(product.asin, scan_id)
            except Exception as exc:
                log.error("_scan_product unhandled asin=%s scan=%s: %s", product.asin, scan_id, exc)
        return scan_id


# ── API endpoints ────────────────────────────────────────────────────────────

@app.post("/scan/sync", summary="Trigger immediate full scan across all zip codes")
async def scan_sync(background_tasks: BackgroundTasks):
    scan_id = str(uuid.uuid4())
    background_tasks.add_task(_run_full_scan)
    return {"status": "scan_started", "scan_id": scan_id, "products": len(PRODUCTS)}


@app.post("/scan/product/{asin}", summary="Scan a single ASIN across all zip codes")
async def scan_single(asin: str, background_tasks: BackgroundTasks):
    scan_id = str(uuid.uuid4())
    background_tasks.add_task(_scan_product, asin, scan_id)
    return {"status": "scan_started", "scan_id": scan_id, "asin": asin}


@app.get("/report/spi", summary="Survival Premium Index — core policy evidence")
async def report_spi():
    results = await calculate_spi(driver)
    flagged = [r for r in results if r.spi_pct >= 5]
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "zip_low_income": "94601 (Oakland)",
        "zip_high_income": "94704 (Berkeley)",
        "total_products_analyzed": len(results),
        "flagged_above_5pct": len(flagged),
        "results": [vars(r) for r in results],
    }


@app.get("/report/eta-gap", summary="Delivery equity — ETA disparity by zip code")
async def report_eta_gap():
    data = await get_eta_gap(driver)
    return {"generated_at": datetime.now(timezone.utc).isoformat(), "results": data}


@app.get("/report/restock-priority", summary="Restock priority — who goes OOS first")
async def report_restock():
    data = await get_restock_priority(driver)
    return {"generated_at": datetime.now(timezone.utc).isoformat(), "results": data}


@app.get("/report/spi-timeseries", summary="SPI over time — detect end-of-month spikes")
async def report_spi_timeseries():
    data = await get_spi_time_series(driver)
    return {"generated_at": datetime.now(timezone.utc).isoformat(), "results": data}


@app.get("/report/ai-summary", summary="DeepSeek R1 policy analysis of current SPI data")
async def report_ai_summary():
    results = await calculate_spi(driver)
    flagged = [vars(r) for r in results if r.spi_pct >= 5]

    if not flagged:
        return {"summary": "No products flagged above 5% SPI threshold yet. Run a scan first."}

    prompt = f"""
Analyze the following Amazon pricing data comparing low-income zip code 94601 (Oakland)
vs high-income zip code 94704 (Berkeley). These products share the same fulfillment center.

Data:
{json.dumps(flagged, indent=2)}

Return a JSON object with these keys:
- "headline": one sentence suitable for a policy brief title
- "key_findings": list of 3 bullet-point strings
- "policy_recommendation": one paragraph recommending legislative action
- "severity": one of ["LOW", "MEDIUM", "HIGH", "CRITICAL"]
"""
    return await _llm_analyze(prompt)


@app.get("/report/legislative-brief", summary="Feature 14 — DeepSeek R1 Legislative Hearing Brief")
async def report_legislative_brief():
    evidence = await get_legislative_evidence(driver)

    if not evidence:
        return {
            "status": "insufficient_data",
            "message": "No same-warehouse 1P price gaps found yet. Run /scan/sync first.",
        }

    prompt = f"""
# [Legislative Analysis Directive]

**Context:** You are acting as a Chief Policy Advisor for a California State Senator.
You have been handed a "Causal Evidence Bundle" from the Shadow Price Monitoring System.

**Objective:** Transform the raw JSON data into a "Legislative Hearing Brief" targeting
algorithmic price discrimination in the Bay Area.

**Input Evidence Bundle:**
{json.dumps(evidence, indent=2, default=str)}

**Report Constraints:**
1. Focus on Causal Proof: Emphasize that price disparities exist WITHIN THE SAME
   FULFILLMENT CENTER (identical warehouse_indicator). This eliminates logistics cost
   as a confounding variable and establishes algorithmic intent.
2. Policy Terminology: Use "The Poverty Premium", "Algorithmic Redlining", and
   "Predatory Pricing" where appropriate.
3. Legal Linkage: Reference California SB-478 Consumer Protection violation.
4. Output Format: Strictly valid JSON with exactly these keys:
   - "brief_header": string — formal title of the legislative brief
   - "causal_proof_statement": string — one paragraph establishing causal evidence
   - "flagged_commodities": list of objects with keys [asin, product_name, spillover_index_pct, policy_risk_level]
   - "legislative_recommendation": string — specific proposed legislative action
   - "urgency_rating": one of ["ROUTINE", "PRIORITY", "URGENT", "EMERGENCY"]
"""
    return await _llm_analyze(prompt)


@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}
