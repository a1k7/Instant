import asyncio
import re
from datetime import datetime
from urllib.parse import quote
from playwright.async_api import Page

MMT_VERTICAL_URLS = {
    "flights": "https://www.makemytrip.com/flights/",
    "hotels": "https://www.makemytrip.com/hotels/",
    "trains": "https://www.makemytrip.com/railways/",
    "buses": "https://www.makemytrip.com/bus-tickets/",
    "cabs": "https://www.makemytrip.com/cabs/",
    "holiday_packages": "https://www.makemytrip.com/holidays-india/",
}


async def dismiss_mmt_popups(page: Page) -> None:
    """
    Aggressively dismisses MakeMyTrip homepage promo modals, 'Extra 10% Off' overlays,
    login nags, notification prompts, and minimizes the floating Myra chatbot.
    """
    selectors = [
        "span[data-cy='closeModal']",
        ".commonModal__close",
        "button[aria-label='Close']",
        "span.close",
        "div[class*='closeModal']",
        "img[alt='minimize']",
        "div[class*='chatClose']",
        "button:has-text('×')",
        "span:has-text('×')",
    ]
    for _ in range(2):
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if await loc.is_visible(timeout=400):
                    await loc.click(force=True)
                    await asyncio.sleep(0.3)
            except Exception:
                pass
        # Press Escape as fallback for generic backdrop modals
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        await asyncio.sleep(0.3)

    # Hide Myra widget / sticky bottom overlays if they still intercept clicks
    try:
        await page.evaluate("""() => {
            const overlays = document.querySelectorAll(
                '[class*="modal"], [class*="overlay"], [id*="webklipper"], [id*="notification"], iframe[src*="chat"]'
            );
            overlays.forEach(el => {
                const txt = (el.innerText || '').toLowerCase();
                if (txt.includes('extra 10% off') || txt.includes('grab up to') || txt.includes('hi i am myra')) {
                    el.style.display = 'none';
                }
            });
        }""")
    except Exception:
        pass


def _parse_price(text: str) -> int:
    nums = re.findall(r"₹\s*([0-9,]+)", text or "")
    if not nums:
        return 0
    vals = [int(n.replace(",", "")) for n in nums]
    # Return the lowest non-zero price shown on the card (discounted price)
    vals = [v for v in vals if v >= 100]
    return min(vals) if vals else 0


def _parse_rating(text: str) -> float:
    m = re.search(r"\b([1-5](?:\.[0-9])?)\s*(?:/5|\s*\(\d+\s*Ratings?\))", text or "", re.I)
    if m:
        return float(m.group(1))
    m2 = re.search(r"(?:Very Good|Excellent|Good|Superb)\s+([1-5](?:\.[0-9])?)", text or "", re.I)
    return float(m2.group(1)) if m2 else 0.0


def rank_options(options: list[dict], sort_by: str = "best_value", limit: int = 4) -> list[dict]:
    """Returns top 3-4 options based on user criteria: price, rating, or balanced value."""
    s = (sort_by or "best_value").lower()
    if "price" in s or "cheap" in s or "low" in s:
        ordered = sorted(options, key=lambda x: (x.get("price_inr") or 999999))
    elif "rating" in s or "best" in s or "top" in s:
        ordered = sorted(options, key=lambda x: (-(x.get("rating") or 0.0), x.get("price_inr") or 999999))
    else:
        # Balanced: high rating + lower price
        ordered = sorted(
            options,
            key=lambda x: (
                (x.get("price_inr") or 999999) / max((x.get("rating") or 3.5), 1.0)
            ),
        )
    return ordered[:limit]


async def scrape_mmt_live_options(
    page: Page,
    vertical: str,
    origin: str = "",
    destination: str = "",
    travel_date: str = "",
    sort_by: str = "best_value",
    limit: int = 4,
) -> dict:
    """
    Single-roof real-time scraper for MakeMyTrip:
    vertical in {'flights', 'hotels', 'trains', 'buses', 'cabs', 'holiday_packages'}
    """
    vertical_key = vertical.lower().strip()
    entry_url = MMT_VERTICAL_URLS.get(vertical_key, MMT_VERTICAL_URLS["flights"])

    await page.goto(entry_url, wait_until="domcontentloaded", timeout=30000)
    await asyncio.sleep(2.5)
    await dismiss_mmt_popups(page)

    # Fill origin/destination/city depending on vertical
    if vertical_key == "hotels" and destination:
        try:
            city_box = page.locator("#city, input[data-cy='city'], label[for='city']").first
            await city_box.click(force=True)
            await asyncio.sleep(0.8)
            inp = page.locator("input[placeholder*='Where do you want to stay' i], .react-autosuggest__input").first
            await inp.fill("")
            await inp.type(destination, delay=40)
            await asyncio.sleep(1.5)
            await page.locator("li[role='option'], .react-autosuggest__suggestions-list li").first.click(force=True)
        except Exception:
            pass
    elif origin and destination and vertical_key in ("flights", "trains", "buses", "cabs"):
        try:
            from_box = page.locator("#fromCity, input[data-cy='fromCity'], label[for='fromCity']").first
            if await from_box.is_visible(timeout=2000):
                await from_box.click(force=True)
                await asyncio.sleep(0.6)
                inp = page.locator("input[placeholder*='From' i], .react-autosuggest__input").first
                await inp.fill("")
                await inp.type(origin, delay=40)
                await asyncio.sleep(1.5)
                await page.locator("li[role='option'], .react-autosuggest__suggestions-list li").first.click(force=True)

            to_box = page.locator("#toCity, input[data-cy='toCity'], label[for='toCity']").first
            if await to_box.is_visible(timeout=2000):
                await to_box.click(force=True)
                await asyncio.sleep(0.6)
                inp2 = page.locator("input[placeholder*='To' i], .react-autosuggest__input").first
                await inp2.fill("")
                await inp2.type(destination, delay=40)
                await asyncio.sleep(1.5)
                await page.locator("li[role='option'], .react-autosuggest__suggestions-list li").first.click(force=True)
        except Exception:
            pass

    # Click Search
    try:
        search_btn = page.locator(
            "#hsw_search_button, a.primaryBtn:has-text('Search'), button:has-text('SEARCH'), button:has-text('Search')"
        ).first
        if await search_btn.is_visible(timeout=2500):
            await search_btn.click(force=True)
            await asyncio.sleep(4.5)
    except Exception:
        pass

    # Dismiss post-search promo popups (like "Extra 10% Off" on Hotels)
    await dismiss_mmt_popups(page)

    # Extract real-time listing cards from DOM
    raw_cards = await page.evaluate("""() => {
        const selectors = [
            '.listingRowOuter',           // Hotels
            '.listingCard',               // Flights
            '.single-train-detail',       // Trains
            '.bus-card',                  // Buses
            '.cabListingRow',             // Cabs
            '.itemCard',                  // Holiday Packages
            '[class*="listingRow"]',
            '[class*="card-wrapper"]',
            '[class*="cabCard"]'
        ];
        const results = [];
        for (const sel of selectors) {
            const nodes = Array.from(document.querySelectorAll(sel));
            if (nodes.length >= 2) {
                for (const el of nodes.slice(0, 15)) {
                    const txt = (el.innerText || '').trim().replace(/\\n+/g, ' | ');
                    if (txt.length > 20 && txt.includes('₹')) {
                        results.push(txt.slice(0, 450));
                    }
                }
                if (results.length > 0) break;
            }
        }
        return results;
    }""")

    parsed_options = []
    for idx, card_txt in enumerate(raw_cards or []):
        price = _parse_price(card_txt)
        rating = _parse_rating(card_txt)
        title_part = card_txt.split("|")[0].strip()
        if price > 0 and title_part:
            parsed_options.append({
                "id": f"mmt_{vertical_key}_{idx}",
                "vertical": vertical_key,
                "title": title_part[:80],
                "summary": card_txt[:220],
                "price_inr": price,
                "rating": rating,
                "booking_platform": "MakeMyTrip",
                "booking_url": page.url,
            })

    ranked = rank_options(parsed_options, sort_by=sort_by, limit=limit)
    shot_path = f"mmt_{vertical_key}_live.png"
    try:
        await page.screenshot(path=shot_path, full_page=False)
    except Exception:
        shot_path = ""

    return {
        "vertical": vertical_key,
        "url": page.url,
        "sort_by": sort_by,
        "screenshot": shot_path,
        "total_found": len(parsed_options),
        "options": ranked,
    }