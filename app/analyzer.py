"""
Causal inference and policy metrics engine.
Computes SPI, warehouse isolation, ETA gap, and restock priority.
Also hosts the GLM-4.7 forensic HTML extractor.
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from neo4j import AsyncDriver
from openai import AsyncOpenAI

from app.models import (
    SAME_WAREHOUSE_PRICE_GAP,
    ETA_GAP_QUERY,
    RESTOCK_PRIORITY_QUERY,
    SPI_TIME_SERIES,
)


# ── GLM-4.7 client ───────────────────────────────────────────────────────────

def _get_glm_client() -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=os.environ["ZHIPU_API_KEY"],
        base_url="https://open.bigmodel.cn/api/paas/v4/",
    )


_GLM_MODEL = "glm-4.7"  # env override: GLM_MODEL=glm-4-plus


_EXTRACTOR_SYSTEM = """\
You are a Forensic Data Extractor specializing in e-commerce HTML analysis.
Your task: extract structured pricing and logistics data from Amazon product page HTML.
Rules:
- Extract ONLY what is explicitly present in the HTML. Never infer or hallucinate values.
- Prices must be tax-free (pre-tax) floats. Strip currency symbols.
- If a field is absent or ambiguous, use null.
- Respond with ONLY a valid JSON object — no markdown fences, no explanation.
"""

_EXTRACTOR_PROMPT = """\
Extract the following fields from this Amazon product page HTML and return as JSON:

{{
  "price": <float | null>,                  // buybox price, tax-free
  "is_1p": <bool | null>,                   // true if "Sold by Amazon.com" or "Ships from Amazon"
  "seller_name": <string | null>,           // exact seller name shown in buybox
  "eta_text": <string | null>,              // full delivery date/window text as shown
  "eta_hours": <int | null>,                // estimated hours until delivery (best guess from text)
  "availability": <string | null>,          // e.g. "In Stock", "Only 3 left", "Currently unavailable"
  "is_prime": <bool | null>,                // true if Prime badge visible on buybox
  "unit_price": <float | null>,             // unit price if shown (e.g. $0.42/oz)
  "warehouse_indicator": <string | null>,   // "Order within X hrs Y mins" countdown or FC hint text
  "delivery_zip_shown": <string | null>     // zip code shown in delivery address line if visible
}}

HTML:
{html}
"""


async def extract_snapshot_from_html(
    html: str,
    asin: str,
    zip_code: str,
    scan_id: str,
    timestamp: str,
    verified_ip: str = "",
    request_id: str = "",
) -> "ProductSnapshot":
    """
    Feed preprocessed Amazon HTML to GLM-4.7 and return a ProductSnapshot.
    GLM acts as the parser — immune to Amazon DOM restructuring.
    """
    from app.scraper import ProductSnapshot  # local import avoids circular

    snap = ProductSnapshot(
        asin=asin,
        zip_code=zip_code,
        scan_id=scan_id,
        timestamp=timestamp,
        verified_ip=verified_ip,
        request_id=request_id,
    )

    prompt = _EXTRACTOR_PROMPT.format(html=html)
    client = _get_glm_client()
    model = os.environ.get("GLM_MODEL", _GLM_MODEL)

    try:
        response = await client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": _EXTRACTOR_SYSTEM},
                {"role": "user", "content": prompt},
            ],
            temperature=0,
            max_tokens=512,
        )
        raw = response.choices[0].message.content or ""
        # Strip accidental markdown fences
        raw = re.sub(r"^```(?:json)?\s*", "", raw.strip())
        raw = re.sub(r"\s*```$", "", raw)
        data: dict = json.loads(raw)

        snap.price = _safe_float(data.get("price"))
        snap.offer_type = "1P" if data.get("is_1p") else ("3P" if data.get("is_1p") is False else "unknown")
        snap.seller_name = data.get("seller_name") or ""
        snap.eta = data.get("eta_text") or ""
        snap.eta_hours = _safe_int(data.get("eta_hours"))
        snap.availability = data.get("availability") or ""
        snap.is_prime = bool(data.get("is_prime"))
        snap.unit_price = _safe_float(data.get("unit_price"))
        snap.warehouse_indicator = data.get("warehouse_indicator") or ""

    except json.JSONDecodeError as exc:
        snap.error = f"glm_parse_error: {exc}"
    except Exception as exc:
        snap.error = f"glm_error: {exc}"

    return snap


def _safe_float(val) -> float | None:
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def _safe_int(val) -> int | None:
    try:
        return int(val) if val is not None else None
    except (TypeError, ValueError):
        return None


ZIP_LOW = "94601"
ZIP_HIGH = "94704"


@dataclass
class SPIResult:
    asin: str
    product_name: str
    category: str
    price_low_income: float
    price_high_income: float
    spi_pct: float
    eta_low: str
    eta_high: str
    avail_low: str
    avail_high: str
    scan_id: str
    captured_at: str
    policy_flag: str = ""

    def __post_init__(self):
        if self.spi_pct >= 10:
            self.policy_flag = "CRITICAL — potential predatory pricing"
        elif self.spi_pct >= 5:
            self.policy_flag = "WARNING — algorithmic discrimination threshold"
        elif self.spi_pct > 0:
            self.policy_flag = "MONITOR"
        else:
            self.policy_flag = "OK"


@dataclass
class WarehouseIsolationResult:
    zip_low: str
    zip_high: str
    shared_warehouse: bool
    warehouse_indicator_low: str
    warehouse_indicator_high: str
    # If True, same-warehouse price gaps are causally attributable to algorithm
    causal_evidence: bool = False

    def __post_init__(self):
        self.causal_evidence = self.shared_warehouse


async def calculate_spi(driver: AsyncDriver) -> list[SPIResult]:
    async with driver.session() as session:
        result = await session.run(
            SAME_WAREHOUSE_PRICE_GAP,
            zip_low=ZIP_LOW,
            zip_high=ZIP_HIGH,
        )
        records = await result.data()

    return [
        SPIResult(
            asin=r["asin"],
            product_name=r["product_name"],
            category=r["category"],
            price_low_income=r["price_low_income"],
            price_high_income=r["price_high_income"],
            spi_pct=r["spi_pct"],
            eta_low=r["eta_low"] or "",
            eta_high=r["eta_high"] or "",
            avail_low=r["avail_low"] or "",
            avail_high=r["avail_high"] or "",
            scan_id=r["scan_id"],
            captured_at=str(r["captured_at"]),
        )
        for r in records
    ]


async def verify_warehouse_isolation(
    snapshots_low: list, snapshots_high: list
) -> list[WarehouseIsolationResult]:
    """
    Compare warehouse_indicator strings between zip codes.
    Identical countdown windows (e.g. "Order within 3 hrs") → same FC.
    """
    results = []
    low_map = {s.asin: s for s in snapshots_low}
    high_map = {s.asin: s for s in snapshots_high}

    for asin in set(low_map) & set(high_map):
        s_low = low_map[asin]
        s_high = high_map[asin]

        # Extract "Order within X hrs Y mins" window — FC fingerprint
        import re
        pattern = r"Order within\s+[\d\s\w]+"
        low_window = re.search(pattern, s_low.warehouse_indicator, re.IGNORECASE)
        high_window = re.search(pattern, s_high.warehouse_indicator, re.IGNORECASE)

        shared = (
            low_window is not None
            and high_window is not None
            and low_window.group(0).strip() == high_window.group(0).strip()
        )

        results.append(
            WarehouseIsolationResult(
                zip_low=s_low.zip_code,
                zip_high=s_high.zip_code,
                shared_warehouse=shared,
                warehouse_indicator_low=s_low.warehouse_indicator,
                warehouse_indicator_high=s_high.warehouse_indicator,
            )
        )
    return results


async def get_eta_gap(driver: AsyncDriver) -> list[dict]:
    async with driver.session() as session:
        result = await session.run(
            ETA_GAP_QUERY, zip_low=ZIP_LOW, zip_high=ZIP_HIGH
        )
        return await result.data()


async def get_restock_priority(driver: AsyncDriver) -> list[dict]:
    async with driver.session() as session:
        result = await session.run(RESTOCK_PRIORITY_QUERY)
        return await result.data()


async def get_spi_time_series(driver: AsyncDriver) -> list[dict]:
    async with driver.session() as session:
        result = await session.run(
            SPI_TIME_SERIES, zip_low=ZIP_LOW, zip_high=ZIP_HIGH
        )
        return await result.data()


# ── Feature 14: Legislative Evidence Engine ──────────────────────────────────

_LEGISLATIVE_QUERY = """
MATCH (z1:ZipCode {zip: '94601'}), (z2:ZipCode {zip: '94704'})
MATCH (z1)-[:HAS_SNAPSHOT]->(s1:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product)
MATCH (z2)-[:HAS_SNAPSHOT]->(s2:PriceSnapshot)-[:FOR_PRODUCT]->(p)
WHERE s1.scan_id = s2.scan_id
  AND s1.warehouse_indicator = s2.warehouse_indicator
  AND s1.offer_type = '1P' AND s2.offer_type = '1P'
  AND s1.price > s2.price
RETURN p.name                                              AS product_name,
       p.asin                                              AS asin,
       s1.price                                            AS poor_price,
       s2.price                                            AS rich_price,
       round((s1.price - s2.price) / s2.price * 100, 2)   AS spillover_index,
       s1.warehouse_indicator                              AS same_fc_proof,
       s1.timestamp                                        AS captured_at
ORDER BY spillover_index DESC
LIMIT 15
"""


async def get_legislative_evidence(driver: AsyncDriver) -> dict | None:
    """
    Feature 14: Extract causal evidence with legal validity.
    Isolates the warehouse variable — identical warehouse_indicator proves
    price gaps cannot be attributed to logistics cost differences.
    """
    async with driver.session() as session:
        result = await session.run(_LEGISLATIVE_QUERY)
        records = await result.data()

    if not records:
        return None

    return {
        "metadata": {
            "analysis_type": "Causal Inference - Same Warehouse Isolation",
            "jurisdiction": "California, Bay Area",
            "statutory_context": "SB-478 (Consumer Protection)",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
        "evidence_samples": records,
    }
