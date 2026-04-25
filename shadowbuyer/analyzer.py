"""
Forensic HTML extractor for ShadowBuyer.
Single responsibility: Amazon HTML → structured JSON via LLM.
API: lanyiapi.com/v1  Model: claude-sonnet-4-6  Key: CLAUDE_API_KEY
"""

import asyncio
import json
import os
import re

from openai import AsyncOpenAI

_MODEL       = "claude-sonnet-4-6"
_HTML_TRUNCATE = 15_000


def get_client() -> AsyncOpenAI:
    return AsyncOpenAI(
        api_key=os.environ.get("CLAUDE_API_KEY"),
        base_url="https://lanyiapi.com/v1",
    )


# ── Forensic extractor ────────────────────────────────────────────────────────

_SYS = """\
You are a Forensic Data Extractor specializing in e-commerce HTML analysis.
Your task: extract structured pricing, coupon, currency, and logistics data from Amazon product page HTML.
Rules:
- Extract ONLY what is explicitly present in the HTML. Never infer or hallucinate values.
- Prices must be tax-free (pre-tax) floats. Strip currency symbols before parsing.
- If a field is absent or ambiguous, use null. Purity > Dimension: a null is better than a guess.
- currency: scan for symbols ($, £, €, ¥, S$) or ISO codes (USD, SGD, GBP, EUR, JPY). Default to "USD" if none detected.
- warehouse_indicator: copy the EXACT text of any "Order within X hrs Y mins" or fulfillment countdown string. This is the causal proof field — do not paraphrase.
- eta_hours: integer hours until earliest delivery. Derive from eta_text if explicit number is present, else null.
- effective_price (calculate yourself):
  - coupon type == "fixed":   effective_price = price - coupon_check.value
  - coupon type == "percent": effective_price = price * (1 - coupon_check.value / 100)
  - coupon type == "none" or exists == false: effective_price = price
  - price is null: effective_price = null
- coupon_check: scan for "Clip coupon", "Apply $X coupon", "Save X%", or any visible discount in the buybox area.
  - exists: true if any such text is found.
  - value: numeric amount (dollars if fixed, percentage points if percent). null if ambiguous.
  - type: "fixed" for "$X off", "percent" for "X% off", "none" if no coupon.
  - manual_review_needed: true if coupon text is present but value cannot be parsed as a number.
- Respond with ONLY a valid JSON object — no markdown fences, no explanation, no trailing text.
"""

_PROMPT = """\
Extract from this Amazon HTML and return JSON exactly matching this schema:
{{
  "price": <float|null>,
  "currency": <string>,
  "is_1p": <bool|null>,
  "seller_name": <string|null>,
  "eta_text": <string|null>,
  "eta_hours": <int|null>,
  "availability": <string|null>,
  "is_prime": <bool|null>,
  "unit_price": <float|null>,
  "warehouse_indicator": <string|null>,
  "delivery_zip_shown": <string|null>,
  "coupon_check": {{
    "exists": <bool>,
    "value": <float|null>,
    "type": <"fixed"|"percent"|"none">,
    "manual_review_needed": <bool>
  }},
  "effective_price": <float|null>
}}

HTML:
{html}
"""

_STRIP_SCRIPT = re.compile(r"<script[^>]*>.*?</script>", re.DOTALL | re.IGNORECASE)
_STRIP_STYLE  = re.compile(r"<style[^>]*>.*?</style>",  re.DOTALL | re.IGNORECASE)
_STRIP_SVG    = re.compile(r"<svg[^>]*>.*?</svg>",      re.DOTALL | re.IGNORECASE)
_COLLAPSE_WS  = re.compile(r"\s{3,}")


def _preprocess(html: str) -> str:
    html = _STRIP_SCRIPT.sub("", html)
    html = _STRIP_STYLE.sub("", html)
    html = _STRIP_SVG.sub("", html)
    html = _COLLAPSE_WS.sub(" ", html)
    return html[:_HTML_TRUNCATE]


async def _extract(html: str, client: AsyncOpenAI) -> dict:
    resp = await asyncio.wait_for(
        client.chat.completions.create(
            model=_MODEL,
            messages=[
                {"role": "system", "content": _SYS},
                {"role": "user",   "content": _PROMPT.format(html=_preprocess(html))},
            ],
            temperature=0,
            max_tokens=600,
        ),
        timeout=60.0,
    )
    raw = resp.choices[0].message.content or ""
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.DOTALL).strip()
    raw = re.sub(r"^```(?:json)?\s*", "", raw)
    raw = re.sub(r"\s*```$", "", raw).strip()
    if not raw:
        raise ValueError("Empty response after stripping")
    return json.loads(raw)


def _safe_float(v) -> float | None:
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _safe_int(v) -> int | None:
    try:
        return int(v) if v is not None else None
    except (TypeError, ValueError):
        return None
