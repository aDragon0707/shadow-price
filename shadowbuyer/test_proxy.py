import asyncio
import json
import os
from dotenv import load_dotenv
from playwright.async_api import async_playwright

load_dotenv()

_WS_URL = os.environ["BRIGHTDATA_WS_URL"]


async def test():
    print(f"Connecting to Scraping Browser...")
    async with async_playwright() as pw:
        browser = await pw.chromium.connect_over_cdp(_WS_URL)
        context = await browser.new_context()

        # Step 1: verify exit IP
        print("Step 1: Exit IP check...")
        page = await context.new_page()
        await page.goto("https://geo.brdtest.com/mygeo.json", timeout=15_000)
        body = await page.inner_text("body")
        geo = json.loads(body)
        print(f"  IP: {geo.get('ip')}  country: {geo.get('country')}  asn: {geo.get('asn')}")
        await page.close()

        # Step 2: Amazon homepage
        print("Step 2: Amazon homepage...")
        page = await context.new_page()
        resp = await page.goto("https://www.amazon.com", wait_until="domcontentloaded", timeout=90_000)
        print(f"  Status: {resp.status if resp else 'None'}")
        await page.close()

        # Step 3: product page
        print("Step 3: Product page (B092KM7P2R)...")
        page = await context.new_page()
        resp2 = await page.goto(
            "https://www.amazon.com/dp/B092KM7P2R?th=1&psc=1",
            wait_until="domcontentloaded",
            timeout=90_000,
        )
        print(f"  Status: {resp2.status if resp2 else 'None'}")
        title = await page.title()
        print(f"  Title: {title}")
        await page.close()

        await context.close()
        await browser.close()
        print("Done.")


asyncio.run(test())
