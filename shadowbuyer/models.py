"""
Neo4j graph schema, Cypher query library, and driver factory.
Graph model: (ZipCode)-[:SERVED_BY]->(Warehouse)
             (ZipCode)-[:HAS_SNAPSHOT]->(PriceSnapshot)-[:FOR_PRODUCT]->(Product)

Cold-start safe: all read queries use OPTIONAL MATCH + coalesce() so an empty
database returns empty lists rather than NoneType errors.
"""

from neo4j import AsyncGraphDatabase, AsyncDriver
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

TAG_SNAPSHOT = """
MATCH (z:ZipCode {zip: $zip})-[:HAS_SNAPSHOT]->(s:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product {asin: $asin})
WHERE s.scan_id = $scan_id
WITH s LIMIT 1
SET s.review_tag = $tag,
    s.review_reason = $reason,
    s.reviewed_at = datetime()
"""

# ── Read / analysis queries ──────────────────────────────────────────────────

# Cold-start safe: OPTIONAL MATCH means no rows returned (not null crash) when
# the database is empty. coalesce() guards any arithmetic on potentially-null prices.
SAME_WAREHOUSE_PRICE_GAP = """
OPTIONAL MATCH (z1:ZipCode {zip: $zip_low})-[:SERVED_BY]->(w:Warehouse)
               <-[:SERVED_BY]-(z2:ZipCode {zip: $zip_high})
OPTIONAL MATCH (z1)-[:HAS_SNAPSHOT]->(s1:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product)
OPTIONAL MATCH (z2)-[:HAS_SNAPSHOT]->(s2:PriceSnapshot)-[:FOR_PRODUCT]->(p)
WHERE s1 IS NOT NULL AND s2 IS NOT NULL
  AND s1.scan_id = s2.scan_id
  AND s1.offer_type = '1P'
  AND s2.offer_type = '1P'
  AND s1.price IS NOT NULL
  AND s2.price IS NOT NULL
RETURN p.asin                                                                    AS asin,
       p.name                                                                    AS product_name,
       p.category                                                                AS category,
       coalesce(s1.price, 0.0)                                                  AS price_low_income,
       coalesce(s2.price, 0.0)                                                  AS price_high_income,
       round(((coalesce(s1.price,0) - coalesce(s2.price,0))
              / coalesce(s2.price,1)) * 100, 2)                                 AS spi_pct,
       coalesce(s1.eta, '')                                                      AS eta_low,
       coalesce(s2.eta, '')                                                      AS eta_high,
       coalesce(s1.availability, '')                                             AS avail_low,
       coalesce(s2.availability, '')                                             AS avail_high,
       s1.scan_id                                                                AS scan_id,
       s1.timestamp                                                              AS captured_at
ORDER BY spi_pct DESC
"""

# 7-day price history for a single ASIN+zip — used by reviewer baseline triage.
# OPTIONAL MATCH + coalesce() returns n=0 on cold start instead of crashing.
PRICE_HISTORY_STATS = """
OPTIONAL MATCH (z:ZipCode {zip: $zip})-[:HAS_SNAPSHOT]->(s:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product {asin: $asin})
WHERE s.offer_type = '1P'
  AND s.price IS NOT NULL
  AND s.timestamp >= datetime() - duration('P7D')
RETURN coalesce(count(s.price), 0)  AS n,
       coalesce(avg(s.price), 0.0)  AS mu,
       coalesce(stdev(s.price), 0.0) AS sigma
"""

ETA_GAP_QUERY = """
OPTIONAL MATCH (z1:ZipCode {zip: $zip_low})-[:HAS_SNAPSHOT]->(s1:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product)
OPTIONAL MATCH (z2:ZipCode {zip: $zip_high})-[:HAS_SNAPSHOT]->(s2:PriceSnapshot)-[:FOR_PRODUCT]->(p)
WHERE s1 IS NOT NULL AND s2 IS NOT NULL AND s1.scan_id = s2.scan_id
RETURN p.name                    AS product,
       coalesce(s1.eta, '')      AS eta_low_income,
       coalesce(s2.eta, '')      AS eta_high_income,
       s1.is_prime               AS prime_low,
       s2.is_prime               AS prime_high,
       s1.scan_id                AS scan_id
ORDER BY p.policy_priority
"""

RESTOCK_PRIORITY_QUERY = """
OPTIONAL MATCH (z:ZipCode)-[:HAS_SNAPSHOT]->(s:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product)
WHERE s IS NOT NULL
  AND (s.availability CONTAINS 'Out of Stock'
    OR s.availability CONTAINS 'Currently unavailable')
RETURN coalesce(z.zip, '')        AS zip,
       coalesce(z.label, '')      AS income_level,
       coalesce(p.name, '')       AS product,
       coalesce(p.asin, '')       AS asin,
       min(s.timestamp)           AS first_stockout,
       count(s)                   AS stockout_count
ORDER BY first_stockout
"""

SPI_TIME_SERIES = """
OPTIONAL MATCH (z1:ZipCode {zip: $zip_low})-[:HAS_SNAPSHOT]->(s1:PriceSnapshot)-[:FOR_PRODUCT]->(p:Product)
OPTIONAL MATCH (z2:ZipCode {zip: $zip_high})-[:HAS_SNAPSHOT]->(s2:PriceSnapshot)-[:FOR_PRODUCT]->(p)
WHERE s1 IS NOT NULL AND s2 IS NOT NULL
  AND s1.scan_id = s2.scan_id
  AND s1.offer_type = '1P'
RETURN coalesce(p.name, '')                                                      AS product,
       s1.timestamp                                                              AS ts,
       round(((coalesce(s1.price,0) - coalesce(s2.price,0))
              / coalesce(s2.price,1)) * 100, 2)                                 AS spi_pct
ORDER BY product, ts
"""
