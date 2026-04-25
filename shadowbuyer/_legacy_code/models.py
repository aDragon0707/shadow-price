"""
Neo4j graph schema and Cypher query library.
Graph model: (ZipCode)-[:SERVED_BY]->(Warehouse)
             (ZipCode)-[:HAS_SNAPSHOT]->(PriceSnapshot)-[:FOR_PRODUCT]->(Product)
"""

from neo4j import AsyncGraphDatabase
from neo4j import AsyncDriver
import os


def get_driver() -> AsyncDriver:
    return AsyncGraphDatabase.driver(
        os.environ["NEO4J_URI"],
        auth=(os.environ["NEO4J_USER"], os.environ["NEO4J_PASSWORD"]),
    )


# ── Schema initialization ────────────────────────────────────────────────────

INIT_CONSTRAINTS = [
    "CREATE CONSTRAINT IF NOT EXISTS FOR (z:ZipCode) REQUIRE z.zip IS UNIQUE",
    "CREATE CONSTRAINT IF NOT EXISTS FOR (p:Product) REQUIRE p.asin IS UNIQUE",
    "CREATE CONSTRAINT IF NOT EXISTS FOR (w:Warehouse) REQUIRE w.indicator IS UNIQUE",
    "CREATE INDEX IF NOT EXISTS FOR (s:PriceSnapshot) ON (s.timestamp)",
    "CREATE INDEX IF NOT EXISTS FOR (s:PriceSnapshot) ON (s.scan_id)",
]


async def init_schema(driver: AsyncDriver) -> None:
    async with driver.session() as session:
        for stmt in INIT_CONSTRAINTS:
            await session.run(stmt)


# ── Write queries ────────────────────────────────────────────────────────────

UPSERT_ZIPCODE = """
MERGE (z:ZipCode {zip: $zip})
SET z.city = $city,
    z.label = $label,
    z.median_income = $median_income,
    z.food_desert = $food_desert
RETURN z
"""

UPSERT_PRODUCT = """
MERGE (p:Product {asin: $asin})
SET p.name = $name,
    p.category = $category,
    p.policy_priority = $policy_priority
RETURN p
"""

UPSERT_WAREHOUSE = """
MERGE (w:Warehouse {indicator: $indicator})
SET w.updated_at = datetime()
RETURN w
"""

LINK_ZIP_TO_WAREHOUSE = """
MATCH (z:ZipCode {zip: $zip})
MATCH (w:Warehouse {indicator: $indicator})
MERGE (z)-[:SERVED_BY]->(w)
"""

CREATE_SNAPSHOT = """
MATCH (z:ZipCode {zip: $zip})
MATCH (p:Product {asin: $asin})
CREATE (s:PriceSnapshot {
    price:               $price,
    offer_type:          $offer_type,
    seller_name:         $seller_name,
    eta:                 $eta,
    availability:        $availability,
    is_prime:            $is_prime,
    unit_price:          $unit_price,
    warehouse_indicator: $warehouse_indicator,
    timestamp:           datetime($timestamp),
    scan_id:             $scan_id
})
MERGE (z)-[:HAS_SNAPSHOT]->(s)
MERGE (s)-[:FOR_PRODUCT]->(p)
RETURN s
"""


# ── Read / analysis queries ──────────────────────────────────────────────────

# Core evidence query: same warehouse, different price (1P only)
SAME_WAREHOUSE_PRICE_GAP = """
MATCH (z1:ZipCode {zip: $zip_low})-[:SERVED_BY]->(w:Warehouse)
      <-[:SERVED_BY]-(z2:ZipCode {zip: $zip_high})
MATCH (z1)-[:HAS_SNAPSHOT]->(s1:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product)
MATCH (z2)-[:HAS_SNAPSHOT]->(s2:PriceSnapshot)-[:FOR_PRODUCT]->(p)
WHERE s1.scan_id = s2.scan_id
  AND s1.offer_type = '1P'
  AND s2.offer_type = '1P'
  AND s1.price IS NOT NULL
  AND s2.price IS NOT NULL
RETURN p.asin                                          AS asin,
       p.name                                          AS product_name,
       p.category                                      AS category,
       s1.price                                        AS price_low_income,
       s2.price                                        AS price_high_income,
       round(((s1.price - s2.price) / s2.price) * 100, 2) AS spi_pct,
       s1.eta                                          AS eta_low,
       s2.eta                                          AS eta_high,
       s1.availability                                 AS avail_low,
       s2.availability                                 AS avail_high,
       s1.scan_id                                      AS scan_id,
       s1.timestamp                                    AS captured_at
ORDER BY spi_pct DESC
"""

# ETA gap: delivery equity
ETA_GAP_QUERY = """
MATCH (z1:ZipCode {zip: $zip_low})-[:HAS_SNAPSHOT]->(s1:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product)
MATCH (z2:ZipCode {zip: $zip_high})-[:HAS_SNAPSHOT]->(s2:PriceSnapshot)-[:FOR_PRODUCT]->(p)
WHERE s1.scan_id = s2.scan_id
RETURN p.name AS product,
       s1.eta AS eta_low_income,
       s2.eta AS eta_high_income,
       s1.is_prime AS prime_low,
       s2.is_prime AS prime_high,
       s1.scan_id AS scan_id
ORDER BY p.policy_priority
"""

# Restock priority: who goes out-of-stock first
RESTOCK_PRIORITY_QUERY = """
MATCH (z:ZipCode)-[:HAS_SNAPSHOT]->(s:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product)
WHERE s.availability CONTAINS 'Out of Stock'
   OR s.availability CONTAINS 'Currently unavailable'
RETURN z.zip AS zip, z.label AS income_level,
       p.name AS product, p.asin AS asin,
       min(s.timestamp) AS first_stockout,
       count(s) AS stockout_count
ORDER BY first_stockout
"""

# SPI time series: detect end-of-month price spikes
SPI_TIME_SERIES = """
MATCH (z1:ZipCode {zip: $zip_low})-[:HAS_SNAPSHOT]->(s1:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product)
MATCH (z2:ZipCode {zip: $zip_high})-[:HAS_SNAPSHOT]->(s2:PriceSnapshot)-[:FOR_PRODUCT]->(p)
WHERE s1.scan_id = s2.scan_id
  AND s1.offer_type = '1P'
RETURN p.name AS product,
       s1.timestamp AS ts,
       round(((s1.price - s2.price) / s2.price) * 100, 2) AS spi_pct
ORDER BY p.name, ts
"""

# 2σ anomaly detection: sliding window of last 30 days per ASIN+zip
# Returns count, mean, stdev — caller decides cold-start (count < 5) vs live check
PRICE_HISTORY_STATS = """
MATCH (z:ZipCode {zip: $zip})-[:HAS_SNAPSHOT]->(s:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product {asin: $asin})
WHERE s.offer_type = '1P'
  AND s.price IS NOT NULL
  AND s.timestamp >= datetime() - duration('P30D')
RETURN count(s.price)      AS n,
       avg(s.price)        AS mu,
       stdev(s.price)      AS sigma
"""
