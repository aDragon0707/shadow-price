"""
ZIP Stability Probe — ShadowBuyer
Tests each candidate ZIP for peer availability and success rate.
Run: python zip_probe.py
"""
import asyncio
import json
import os
from dotenv import load_dotenv
load_dotenv()

import httpx

_BRD_USER = os.environ.get("BRD_RESIDENTIAL_USER", "")
_BRD_PASS = os.environ.get("BRD_RESIDENTIAL_PASS", "")
_BRD_HOST = os.environ.get("BRD_HOST", "brd.superproxy.io")
_BRD_PORT = os.environ.get("BRD_PORT", "33335")

CANDIDATES = {
    "HIGH":    ["94027", "94301", "94022", "94024", "94010"],
    "LOW":     ["90011", "90044", "90003", "90037"],
    "CONTROL": ["95834", "95833", "95608", "95670"],
}

TRIALS = 10  # requests per ZIP


async def probe_once(zip_code: str, trial: int) -> dict:
    session = f"probe{zip_code}t{trial}"
    username = f"{_BRD_USER}-country-us-zip-{zip_code}-session-{session}"
    proxy_url = f"http://{username}:{_BRD_PASS}@{_BRD_HOST}:{_BRD_PORT}"
    try:
        async with httpx.AsyncClient(proxy=proxy_url, verify=False, timeout=15.0) as client:
            resp = await client.get("http://geo.brdtest.com/mygeo.json")
            raw = resp.text.strip()
            if not raw:
                return {"zip": zip_code, "trial": trial, "ok": False, "got": "", "reason": "empty"}
            data = resp.json()
            got = (data.get("geo") or {}).get("postal_code", "")
            ip  = data.get("ip", "?")
            asn = (data.get("asn") or {}).get("asnum", "?")
            return {"zip": zip_code, "trial": trial, "ok": got == zip_code, "got": got, "ip": ip, "asn": asn}
    except Exception as e:
        return {"zip": zip_code, "trial": trial, "ok": False, "got": "", "reason": str(e)[:60]}


async def test_zip(zip_code: str) -> dict:
    tasks = [probe_once(zip_code, i) for i in range(TRIALS)]
    results = await asyncio.gather(*tasks)
    successes = [r for r in results if r["ok"]]
    empties   = [r for r in results if r.get("reason") == "empty"]
    asns      = list({r.get("asn") for r in successes if r.get("asn")})
    return {
        "zip":         zip_code,
        "success":     len(successes),
        "empty":       len(empties),
        "total":       TRIALS,
        "rate":        f"{len(successes)/TRIALS*100:.0f}%",
        "asns":        asns[:5],
    }


async def main():
    print(f"Testing {sum(len(v) for v in CANDIDATES.values())} ZIPs × {TRIALS} trials each...\n")
    for band, zips in CANDIDATES.items():
        print(f"── {band} band ──────────────────────")
        results = []
        for zip_code in zips:
            r = await test_zip(zip_code)
            results.append(r)
            print(f"  {zip_code}  success={r['success']}/{TRIALS} ({r['rate']})  "
                  f"empty={r['empty']}  asns={r['asns']}")
        best = max(results, key=lambda x: x["success"])
        print(f"  → BEST: {best['zip']} ({best['rate']} success rate)\n")


if __name__ == "__main__":
    asyncio.run(main())
