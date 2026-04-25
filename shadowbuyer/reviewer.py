"""
Intelligent Reviewer Agent — 3-step decision pipeline per snapshot.

Step A: Statistical triage — fetch 7-day baseline from Neo4j, compute variance.
Step B: LLM escalation — if price variance > 20%, ask the model to judge context.
Step C: Tag the Neo4j node as VERIFIED_PROMO | VERIFIED_PRICE_STABLE | PARSER_FAILURE_ANOMALY.

Cold-start safe: n < 5 historical points → skip stats, go straight to LLM triage.
"""

import asyncio
import json
import re

from neo4j import AsyncDriver
from openai import AsyncOpenAI

from models import PRICE_HISTORY_STATS, TAG_SNAPSHOT

_MODEL              = "claude-sonnet-4-6"
_VARIANCE_THRESHOLD = 0.20  # CV above this triggers LLM escalation
_MIN_HISTORY        = 5     # samples required for reliable baseline

_VALID_TAGS = frozenset({"VERIFIED_PROMO", "VERIFIED_PRICE_STABLE", "PARSER_FAILURE_ANOMALY"})

_REVIEW_SYSTEM = """\
You are a forensic pricing analyst for a consumer-protection research project.
You will receive a structured context object describing a single Amazon price snapshot
that has been flagged as a statistical anomaly (price deviated >20% from the 7-day baseline).

Your job: determine whether the deviation is explained by a legitimate promotion,
or whether it is likely a parser failure / data artifact.

Rules:
- A VERIFIED_PROMO requires: coupon_exists=true AND a plausible coupon_value that
  accounts for most of the price gap, OR warehouse_indicator text consistent with
  a Prime Day / Lightning Deal pattern.
- A PARSER_FAILURE_ANOMALY is likely when: price is suspiciously round (e.g. 0.0, 1.0,
  9999.0), coupon_exists=false but the gap is large, or the html_snippet contains
  error/captcha/robot-check signals.
- VERIFIED_PRICE_STABLE means the deviation is within normal noise after accounting
  for the coupon or other visible discount — no action needed.

Respond with ONLY a JSON object, no markdown:
{
  "tag": "<VERIFIED_PROMO|VERIFIED_PRICE_STABLE|PARSER_FAILURE_ANOMALY>",
  "reason": "<one sentence explaining the decision>"
}
"""

_REVIEW_PROMPT = """\
Snapshot context:
{context_json}

Classify this snapshot and return JSON.
"""


async def run_reviewer_agent(
    driver: AsyncDriver,
    client: AsyncOpenAI,
    snap_dict: dict,
) -> str:
    """
    Full 3-step review pipeline for one snapshot dict (keys match Snapshot fields).
    Returns the tag string applied to the Neo4j node.
    """
    tag, reason = await _step_a_triage(driver, client, snap_dict)

    try:
        await _write_tag(
            driver,
            asin=snap_dict.get("asin", ""),
            zip_code=snap_dict.get("zip_code", ""),
            scan_id=snap_dict.get("scan_id", ""),
            tag=tag,
            reason=reason,
        )
    except Exception as e:
        print(f"  [reviewer] neo4j tag write failed: {str(e)[:120]}")

    print(f"  [reviewer] {snap_dict.get('asin')} {snap_dict.get('zip_code')} → {tag} | {reason}")
    return tag


async def _step_a_triage(
    driver: AsyncDriver,
    client: AsyncOpenAI,
    snap_dict: dict,
) -> tuple[str, str]:
    """Returns (tag, reason). Escalates to LLM if variance > threshold or cold-start."""
    price = snap_dict.get("price")
    if price is None:
        return "PARSER_FAILURE_ANOMALY", "price is null — extraction failed"

    asin     = snap_dict.get("asin", "")
    zip_code = snap_dict.get("zip_code", "")

    try:
        async with driver.session() as session:
            result = await session.run(PRICE_HISTORY_STATS, zip=zip_code, asin=asin)
            row = await result.single()
    except Exception as e:
        return await _step_b_llm(client, snap_dict, reason_prefix=f"db_error:{str(e)[:80]}")

    n     = round(row["n"])         if row and row["n"]     is not None else 0
    mu    = float(row["mu"])        if row and row["mu"]    is not None else 0.0
    sigma = float(row["sigma"])     if row and row["sigma"] is not None else 0.0

    if n < _MIN_HISTORY:
        return await _step_b_llm(
            client, snap_dict,
            reason_prefix=f"cold_start:n={n} — insufficient baseline",
        )

    cv = (sigma / mu) if mu > 0 else 0.0
    if cv <= _VARIANCE_THRESHOLD:
        return "VERIFIED_PRICE_STABLE", f"cv={cv:.3f} within threshold (mu={mu:.2f} n={n})"

    return await _step_b_llm(
        client, snap_dict,
        reason_prefix=f"high_variance:cv={cv:.3f} mu={mu:.2f} sigma={sigma:.2f} n={n}",
    )


async def _step_b_llm(
    client: AsyncOpenAI,
    snap_dict: dict,
    reason_prefix: str = "",
) -> tuple[str, str]:
    """Step B: ask the LLM to classify the anomaly. Returns (tag, reason)."""
    context = {
        "asin":                snap_dict.get("asin"),
        "zip_code":            snap_dict.get("zip_code"),
        "price":               snap_dict.get("price"),
        "effective_price":     snap_dict.get("effective_price"),
        "coupon_exists":       snap_dict.get("coupon_exists"),
        "coupon_value":        snap_dict.get("coupon_value"),
        "coupon_type":         snap_dict.get("coupon_type"),
        "warehouse_indicator": (snap_dict.get("warehouse_indicator") or "")[:120],
        "offer_type":          snap_dict.get("offer_type"),
        "availability":        snap_dict.get("availability"),
        "is_prime":            snap_dict.get("is_prime"),
        "baseline_note":       reason_prefix,
    }

    try:
        resp = await asyncio.wait_for(
            client.chat.completions.create(
                model=_MODEL,
                messages=[
                    {"role": "system", "content": _REVIEW_SYSTEM},
                    {"role": "user",   "content": _REVIEW_PROMPT.format(
                        context_json=json.dumps(context, indent=2)
                    )},
                ],
                temperature=0,
                max_tokens=200,
            ),
            timeout=60.0,
        )
        raw = resp.choices[0].message.content or ""
        raw = re.sub(r"^```(?:json)?\s*", "", raw.strip())
        raw = re.sub(r"\s*```$", "", raw).strip()
        data   = json.loads(raw)
        tag    = data.get("tag", "PARSER_FAILURE_ANOMALY")
        reason = data.get("reason", "")[:300]
        if tag not in _VALID_TAGS:
            tag    = "PARSER_FAILURE_ANOMALY"
            reason = f"llm_returned_unknown_tag: {reason}"
        return tag, reason
    except Exception as e:
        return "PARSER_FAILURE_ANOMALY", f"llm_error:{str(e)[:180]}"


async def _write_tag(
    driver: AsyncDriver,
    asin: str,
    zip_code: str,
    scan_id: str,
    tag: str,
    reason: str,
) -> None:
    async with driver.session() as session:
        await session.run(
            TAG_SNAPSHOT,
            zip=zip_code,
            asin=asin,
            scan_id=scan_id,
            tag=tag,
            reason=reason,
        )
