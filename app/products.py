"""
Target ASIN list — ordered by policy impact.
Focus: price-inelastic necessities where algorithmic surcharges = de facto poverty tax.
"""

from dataclasses import dataclass


@dataclass
class Product:
    asin: str
    name: str
    category: str
    policy_priority: int  # 1=highest
    notes: str


PRODUCTS: list[Product] = [
    Product(
        asin="B07FXNVFMK",
        name="Similac Pro-Advance Infant Formula 30oz",
        category="infant_formula",
        policy_priority=1,
        notes="Price-inelastic; surcharge = infant welfare violation",
    ),
    Product(
        asin="B07B48BPKK",
        name="Enfamil NeuroPro Infant Formula 20.7oz",
        category="infant_formula",
        policy_priority=2,
        notes="Control group for Similac; cross-brand SPI comparison",
    ),
    Product(
        asin="B00I6BKXZM",
        name="Children's Tylenol Pain+Fever 8oz",
        category="otc_medicine",
        policy_priority=3,
        notes="Post-pandemic policy sensitivity; OTC drug equity",
    ),
    Product(
        asin="B07KXQX3S2",
        name="Advil Ibuprofen 200mg 200ct",
        category="otc_medicine",
        policy_priority=4,
        notes="Bulk OTC; unit price comparison critical",
    ),
    Product(
        asin="B07KXQX3S3",
        name="Pampers Swaddlers Diapers Size 1 198ct",
        category="baby_care",
        policy_priority=5,
        notes="Bulk baby necessity; unit price vs small pack",
    ),
    Product(
        asin="B00A5JKZXE",
        name="Tide Original Liquid Detergent 152oz",
        category="household",
        policy_priority=6,
        notes="Bulk household; classic poverty premium item",
    ),
    Product(
        asin="B00BWLPJYU",
        name="Lysol Disinfectant Spray 19oz 2-pack",
        category="household",
        policy_priority=7,
        notes="Restock priority monitor — high demand during outbreaks",
    ),
    Product(
        asin="B07THBQXZR",
        name="Mahatma Extra Long Grain White Rice 20lb",
        category="staple_food",
        policy_priority=8,
        notes="Staple food; food desert pricing signal",
    ),
    Product(
        asin="B07KXQX3S4",
        name="Pampers Baby Wipes Sensitive 9x Pop-Top 504ct",
        category="baby_care",
        policy_priority=9,
        notes="Bulk baby care; unit price analysis",
    ),
    Product(
        asin="B07KXQX3S5",
        name="Charmin Ultra Soft Toilet Paper 30 Mega Rolls",
        category="household",
        policy_priority=10,
        notes="Bulk household staple; restock priority monitor",
    ),
]

ZIP_CODES = {
    "94601": {
        "city": "Oakland",
        "label": "low_income",
        "median_income": 35000,
        "food_desert": True,
    },
    "94704": {
        "city": "Berkeley",
        "label": "high_income",
        "median_income": 89000,
        "food_desert": False,
    },
    "98101": {
        "city": "Seattle",
        "label": "control_national",
        "median_income": 72000,
        "food_desert": False,
    },
}
