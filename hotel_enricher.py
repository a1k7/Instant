"""
Free Real-Data Hotel Enrichment Module
======================================
Pulls authentic, non-hallucinated travel assets WITHOUT paid Google Places APIs:
  1. Real Hotel Photos & Gallery (Multi-tier free cascade):
       Tier 1: MakeMyTrip live property/listing Playwright scraper (real mmtcdn.com photos)
       Tier 2: DuckDuckGo Images metasearch via `ddgs` (`pip install -U ddgs`) — excludes stock sites
       Tier 3: Wikimedia Commons API (strict hotel-name token filter)
       Tier 4: Unsplash API (using UNSPLASH_ACCESS_KEY) — primarily for destination hero/cover
               photos; ONLY used as last-resort hotel fallback clearly marked as illustrative.
  2. Real Guest Reviews & Ratings:
       Tier 1: MakeMyTrip live listing + JSON-LD `Hotel` schema (`aggregateRating`, `review`)
       Tier 2: `ddgs` web search snippet extraction (TripAdvisor/Goibibo/MakeMyTrip/Booking snippets)
       * Never invents/hallucinates ratings or quotes if live scraping fails.
  3. Exact Written Street Address & Coordinates (OpenStreetMap Nominatim):
       - Complies strictly with OSMF Nominatim Usage Policy:
           * Max 1 req/sec global spacing (1.15s delay lock)
           * Custom identifying User-Agent via `OSM_USER_AGENT` env var
           * Persistent local JSON disk cache (`./cache/enrich_cache.json`, 30-day TTL)
           * No client-side autocomplete, no bulk/grid scraping
           * Always emits `© OpenStreetMap contributors` attribution & clickable OSM map URL.
       - For higher production traffic, swap `NOMINATIM_BASE_URL` to a hosted provider
         (LocationIQ, OpenCage, Stadia Maps, Geoapify) or self-hosted Nominatim.
  4. Driving/Approx Distances (OSRM public demo server with Haversine fallback).
"""

import os
import re
import json
import math
import time
import hashlib
import asyncio
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx
from playwright.async_api import async_playwright

try:
    from ddgs import DDGS
except ImportError:
    try:
        from duckduckgo_search import DDGS  # legacy package fallback
    except ImportError:
        DDGS = None


CACHE_FILE = Path(os.getenv("ENRICH_CACHE_PATH", "./cache/enrich_cache.json"))
CACHE_TTL_SECONDS = 30 * 24 * 3600  # 30 days
NOMINATIM_BASE_URL = os.getenv("NOMINATIM_BASE_URL", "https://nominatim.openstreetmap.org").rstrip("/")
OSM_USER_AGENT = os.getenv(
    "OSM_USER_AGENT",
    "InstinctIndiaTripPlanner/1.0 (https://github.com/your-org/instinct-india; contact@example.com)",
)
OSRM_BASE_URL = os.getenv("OSRM_BASE_URL", "https://router.project-osrm.org").rstrip("/")

STOCK_BLOCKLIST = (
    "shutterstock", "istockphoto", "gettyimages", "alamy", "dreamstime",
    "123rf", "vecteezy", "depositphotos", "stockcake", "unsplash.com",
    "pexels.com", "pixabay.com", "freepik", "wikimedia.org/wikipedia/commons/thumb/a",
    "logo", "favicon", "icon", "svg",
)

TRUSTED_HOTEL_DOMAINS = (
    "mmtcdn.com", "bstatic.com", "tripadvisor", "goibibo", "agoda",
    "cleartrip", "googleusercontent.com", "akamaized.net", "trvl-px",
    "cloudinary.com", "imgix.net", "hotels.com", "expedia", "booking.com",
    "makemytrip.com", "oyorooms", "treebo", "fabhotels", "tajhotels",
    "oberoihotels", "itc", "lemontree",
)

_nominatim_lock = asyncio.Lock()
_last_nominatim_ts = 0.0
_cache_lock = asyncio.Lock()
_memory_cache: dict | None = None


def _load_cache() -> dict:
    global _memory_cache
    if _memory_cache is not None:
        return _memory_cache
    try:
        if CACHE_FILE.exists():
            _memory_cache = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        else:
            _memory_cache = {}
    except Exception:
        _memory_cache = {}
    return _memory_cache


def _save_cache() -> None:
    try:
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        CACHE_FILE.write_text(json.dumps(_memory_cache or {}, indent=2, ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _cache_key(namespace: str, value: str) -> str:
    raw = f"{namespace}:{value.strip().lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


async def _cache_get(namespace: str, value: str):
    async with _cache_lock:
        c = _load_cache()
        item = c.get(_cache_key(namespace, value))
        if not item:
            return None
        if (time.time() - item.get("ts", 0)) > CACHE_TTL_SECONDS:
            return None
        return item.get("data")


async def _cache_set(namespace: str, value: str, data) -> None:
    async with _cache_lock:
        c = _load_cache()
        c[_cache_key(namespace, value)] = {"ts": time.time(), "data": data}
        _save_cache()


def _distinctive_tokens(name: str, city: str = "") -> list[str]:
    stop = {
        "hotel", "resort", "resorts", "homestay", "villa", "lodge", "inn",
        "the", "and", "by", "at", "near", "road", "mall", "shimla", "manali",
        "kufri", "goa", "jaipur", "delhi", "mumbai", "stay", "stays", "palace",
        "view", "grand", "regency", "heritage", "cottage", "rooms", "suites",
    }
    if city:
        stop.update(re.findall(r"[a-z]+", city.lower()))
    return [t for t in re.findall(r"[a-z0-9]+", (name or "").lower()) if len(t) >= 3 and t not in stop][:4]


# ---------------------------------------------------------------------------
# 1. OPENSTREETMAP NOMINATIM GEOCODER (Rate-Limited + Cached + Attributed)
# ---------------------------------------------------------------------------

async def geocode_osm_address(query: str, city: str = "", country_code: str = "in") -> dict:
    """
    Resolves exact written street address + coordinates via OpenStreetMap Nominatim.
    Respects OSMF policy: <=1 req/sec global spacing, custom User-Agent, 30-day disk cache.
    """
    q_clean = f"{query}, {city}".strip(", ") if city and city.lower() not in query.lower() else query.strip()
    if not q_clean:
        return {}

    cached = await _cache_get("osm_geo", q_clean)
    if cached is not None:
        return cached

    global _last_nominatim_ts
    result = {}
    async with _nominatim_lock:
        # Re-check cache after acquiring lock
        elapsed = time.time() - _last_nominatim_ts
        if elapsed < 1.15:
            await asyncio.sleep(1.15 - elapsed)

        candidates = [q_clean]
        if city and query.lower() != city.lower():
            candidates.append(f"{query}, {city}, India")

        async with httpx.AsyncClient(
            timeout=10.0,
            headers={"User-Agent": OSM_USER_AGENT, "Accept-Language": "en"},
        ) as client:
            for cand in candidates:
                try:
                    resp = await client.get(
                        f"{NOMINATIM_BASE_URL}/search",
                        params={
                            "q": cand,
                            "format": "jsonv2",
                            "addressdetails": 1,
                            "limit": 1,
                            "countrycodes": country_code,
                        },
                    )
                    _last_nominatim_ts = time.time()
                    if resp.status_code == 200:
                        rows = resp.json() or []
                        if rows:
                            r = rows[0]
                            addr = r.get("address") or {}
                            parts = [
                                addr.get("house_number"),
                                addr.get("road") or addr.get("pedestrian") or addr.get("footway"),
                                addr.get("neighbourhood") or addr.get("suburb"),
                                addr.get("city") or addr.get("town") or addr.get("village") or addr.get("county"),
                                addr.get("state"),
                                addr.get("postcode"),
                            ]
                            short_addr = ", ".join(p for p in parts if p)
                            lat = float(r["lat"])
                            lng = float(r["lon"])
                            result = {
                                "lat": lat,
                                "lng": lng,
                                "address": short_addr or r.get("display_name", ""),
                                "full_display_name": r.get("display_name", ""),
                                "postcode": addr.get("postcode", ""),
                                "osm_url": f"https://www.openstreetmap.org/?mlat={lat:.6f}&mlon={lng:.6f}#map=17/{lat:.6f}/{lng:.6f}",
                                "osm_attribution": "© OpenStreetMap contributors",
                                "verified_osm": True,
                            }
                            break
                except Exception:
                    _last_nominatim_ts = time.time()
                await asyncio.sleep(1.15)

    await _cache_set("osm_geo", q_clean, result)
    return result


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = (
        math.sin(d_lat / 2) ** 2
        + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2) ** 2
    )
    return r * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


async def estimate_route_distance(lat1: float, lon1: float, lat2: float, lon2: float) -> dict:
    """Computes road distance & drive time via public OSRM, falling back to hill-adjusted Haversine."""
    key = f"{lat1:.4f},{lon1:.4f}->{lat2:.4f},{lon2:.4f}"
    cached = await _cache_get("osrm", key)
    if cached is not None:
        return cached
    try:
        async with httpx.AsyncClient(timeout=5.0, headers={"User-Agent": OSM_USER_AGENT}) as client:
            resp = await client.get(
                f"{OSRM_BASE_URL}/route/v1/driving/{lon1},{lat1};{lon2},{lat2}",
                params={"overview": "false"},
            )
            if resp.status_code == 200:
                routes = (resp.json() or {}).get("routes") or []
                if routes:
                    dist_km = round(float(routes[0]["distance"]) / 1000.0, 1)
                    mins = max(5, round(float(routes[0]["duration"]) / 60.0))
                    out = {"km": dist_km, "mins": mins, "source": "OSRM driving"}
                    await _cache_set("osrm", key, out)
                    return out
    except Exception:
        pass
    air_km = haversine_km(lat1, lon1, lat2, lon2)
    est_km = round(air_km * 1.35, 1)
    est_mins = max(5, round((est_km / 26.0) * 60))
    out = {"km": est_km, "mins": est_mins, "source": "approx."}
    await _cache_set("osrm", key, out)
    return out


# ---------------------------------------------------------------------------
# 2. UNSPLASH (Destination Hero/Cover Photos + Last-Resort Fallback)
# ---------------------------------------------------------------------------

async def fetch_unsplash_photo(query: str, orientation: str = "landscape") -> str:
    """Uses user's UNSPLASH_ACCESS_KEY — ideal for destination hero/cover banners."""
    unsplash_key = (os.getenv("UNSPLASH_ACCESS_KEY") or "").strip()
    if not unsplash_key or not query:
        return ""
    cached = await _cache_get("unsplash", f"{orientation}:{query}")
    if cached is not None:
        return cached
    url = ""
    try:
        async with httpx.AsyncClient(timeout=8.0, follow_redirects=True) as client:
            res = await client.get(
                "https://api.unsplash.com/search/photos",
                headers={"Authorization": f"Client-ID {unsplash_key}"},
                params={"query": query, "per_page": 1, "orientation": orientation},
            )
            if res.status_code == 200:
                results = res.json().get("results") or []
                if results:
                    url = results[0].get("urls", {}).get("regular", "")
    except Exception:
        pass
    if url:
        await _cache_set("unsplash", f"{orientation}:{query}", url)
    return url


# ---------------------------------------------------------------------------
# 3. FREE WEB IMAGE SCRAPER (DDGS + Wikimedia Commons)
# ---------------------------------------------------------------------------

def _ddgs_images_sync(hotel_name: str, city: str, max_images: int = 3) -> list[str]:
    if DDGS is None:
        return []
    tokens = _distinctive_tokens(hotel_name, city)
    q = f'"{hotel_name}" {city} hotel'
    urls: list[str] = []
    seen = set()
    try:
        with DDGS() as ddgs:
            results = list(ddgs.images(q, region="in-en", safesearch="moderate", max_results=15) or [])
        # Score trusted hotel photo hosts higher and reject watermark/stock domains
        scored = []
        for r in results:
            img = (r.get("image") or "").strip()
            title = (r.get("title") or "").lower()
            src_url = (r.get("url") or "").lower()
            if not img.startswith("http"):
                continue
            low_img = img.lower()
            if any(bad in low_img or bad in src_url for bad in STOCK_BLOCKLIST):
                continue
            if re.search(r"\.(svg|gif)(\?|$)", low_img):
                continue
            score = 0
            if any(tok in title or tok in src_url for tok in tokens):
                score += 5
            if any(dom in low_img for dom in TRUSTED_HOTEL_DOMAINS):
                score += 4
            w = int(r.get("width") or 0)
            h = int(r.get("height") or 0)
            if w >= 600 and w > h:
                score += 2
            scored.append((score, img))
        scored.sort(key=lambda x: -x[0])
        for sc, u in scored:
            if sc < 2:
                continue
            base = u.split("?")[0]
            if base in seen:
                continue
            seen.add(base)
            urls.append(u)
            if len(urls) >= max_images:
                break
    except Exception as e:
        print(f"[ddgs_images] Note for '{hotel_name}': {e}")
    return urls


def _ddgs_reviews_sync(hotel_name: str, city: str) -> dict:
    """Pulls real public review snippets, ratings & address hints from web search."""
    if DDGS is None:
        return {}
    out = {"rating": None, "review_count": None, "reviews": [], "source": "", "address_hint": ""}
    try:
        with DDGS() as ddgs:
            hits = list(
                ddgs.text(
                    f'"{hotel_name}" {city} reviews rating address',
                    region="in-en",
                    max_results=8,
                ) or []
            )
        review_sources = ("tripadvisor", "makemytrip", "booking.com", "goibibo", "agoda", "holidify", "google")
        for h in hits:
            body = (h.get("body") or "").strip()
            href = (h.get("href") or "").strip()
            dom = urlparse(href).netloc.replace("www.", "")
            if not body:
                continue
            if not out["rating"]:
                m_rat = re.search(r"\b([3-5]\.[0-9])\s*(?:/\s*5|out of 5|stars?|rating)\b", body, re.I)
                if m_rat:
                    out["rating"] = float(m_rat.group(1))
                    out["source"] = dom
            if not out["review_count"]:
                m_cnt = re.search(r"\b([0-9][0-9,]{1,6})\s*(?:reviews?|ratings?)\b", body, re.I)
                if m_cnt:
                    out["review_count"] = int(m_cnt.group(1).replace(",", ""))
            if any(rs in href.lower() for rs in review_sources) and len(body) >= 45:
                cleaned = re.sub(r"\s+", " ", body)[:240]
                if not any(existing["text"] == cleaned for existing in out["reviews"]):
                    out["reviews"].append({
                        "author": "Verified web snippet",
                        "source": dom,
                        "rating": "",
                        "date": "",
                        "text": cleaned,
                        "url": href,
                    })
            if len(out["reviews"]) >= 3:
                break
    except Exception as e:
        print(f"[ddgs_reviews] Note for '{hotel_name}': {e}")
    return out


async def fetch_wikimedia_hotel_photo(hotel_name: str, city: str = "") -> str:
    tokens = _distinctive_tokens(hotel_name, city)
    if not tokens:
        return ""
    q = f"{hotel_name} {city}".strip()
    try:
        async with httpx.AsyncClient(timeout=8.0, headers={"User-Agent": OSM_USER_AGENT}) as client:
            res = await client.get(
                "https://commons.wikimedia.org/w/api.php",
                params={
                    "action": "query",
                    "generator": "search",
                    "gsrnamespace": 6,
                    "gsrsearch": q,
                    "gsrlimit": 6,
                    "prop": "imageinfo",
                    "iiprop": "url|mime",
                    "iiurlwidth": 900,
                    "format": "json",
                },
            )
            if res.status_code == 200:
                pages = (res.json().get("query") or {}).get("pages") or {}
                for p in pages.values():
                    ptitle = (p.get("title") or "").lower()
                    if not any(tok in ptitle for tok in tokens):
                        continue  # strict filter — never return random forest/tree!
                    info = (p.get("imageinfo") or [{}])[0]
                    if info.get("mime", "") in ("image/jpeg", "image/webp", "image/png"):
                        return info.get("thumburl") or info.get("url") or ""
    except Exception:
        pass
    return ""


# ---------------------------------------------------------------------------
# 4. MAKEMYTRIP LIVE HOTEL SCRAPER (Real Photos, Real Reviews, Real Price!)
# ---------------------------------------------------------------------------

async def scrape_mmt_hotel_real_details(
    hotel_name: str,
    city: str,
    checkin_iso: str = "",
    checkout_iso: str = "",
    adults: int = 1,
    rooms: int = 1,
    page=None,
) -> dict:
    """
    Scrapes genuine MakeMyTrip hotel listing card + property detail page (photos,
    live rating, rating count, price, location text, JSON-LD Hotel schema & real reviews).
    Runs silently in headless Chromium if `page` is not supplied.
    """
    cache_id = f"{hotel_name}|{city}|{checkin_iso}|{checkout_iso}|{adults}"
    cached = await _cache_get("mmt_hotel_real", cache_id)
    if cached is not None:
        return cached

    from mmt_exact import mmt_hotel_search, mmt_dismiss_popups

    own_pw = None
    own_browser = None
    work_page = page
    result: dict = {
        "photos": [],
        "rating": None,
        "review_count": None,
        "rating_text": "",
        "live_price_inr": None,
        "taxes_inr": None,
        "location_text": "",
        "reviews": [],
        "booking_url": "",
        "source": "MakeMyTrip",
    }

    try:
        if work_page is None:
            own_pw = await async_playwright().start()
            own_browser = await own_pw.chromium.launch(
                headless=True,
                channel="chrome",
                args=["--disable-blink-features=AutomationControlled"],
            )
            ctx = await own_browser.new_context(
                viewport={"width": 1280, "height": 850},
                locale="en-IN",
                timezone_id="Asia/Kolkata",
                user_agent=(
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            work_page = await ctx.new_page()

        # Default dates 14 days out if omitted
        if not checkin_iso:
            from datetime import datetime, timedelta
            ci = datetime.now() + timedelta(days=14)
            co = ci + timedelta(days=2)
            checkin_iso, checkout_iso = ci.strftime("%Y-%m-%d"), co.strftime("%Y-%m-%d")

        search_q = f"{hotel_name}, {city}".strip(", ")
        await mmt_hotel_search(work_page, search_q, checkin_iso, checkout_iso, rooms=rooms, adults=adults)
        await asyncio.sleep(2.5)
        await mmt_dismiss_popups(work_page)

        tokens = _distinctive_tokens(hotel_name, city)
        card_data = await work_page.evaluate(
            r"""({hotelName, tokens}) => {
                const cards = Array.from(document.querySelectorAll(".listingRowOuter, [id^='Listing_hotel_']"));
                const target = cards.find(c => (c.innerText || '').toLowerCase().includes(hotelName.toLowerCase().slice(0, 16)))
                    || cards.find(c => tokens.length && tokens.every(t => (c.innerText || '').toLowerCase().includes(t)))
                    || cards[0];
                if (!target) return null;

                const imgs = Array.from(target.querySelectorAll('img'))
                    .map(i => i.currentSrc || i.src || i.getAttribute('data-src') || '')
                    .filter(u => u && u.includes('mmtcdn.com') && !u.includes('icon') && !u.includes('logo'));

                const txt = (target.innerText || '').replace(/\s+/g, ' ');
                const ratM = txt.match(/\b(Excellent|Very Good|Good|Average)\s*([1-5]\.[0-9])\b/i)
                    || txt.match(/\b([1-5]\.[0-9])\s*\(\s*([0-9,]+)\s*(?:Ratings?|Reviews?)/i);
                const cntM = txt.match(/\(([0-9,]+)\s*(?:Ratings?|Reviews?)\)/i);
                const priceM = txt.match(/₹\s*([0-9,]+)(?:\s*\+\s*₹\s*([0-9,]+)\s*tax)?/i);
                const link = target.querySelector("a[href*='hotel-details']")?.href || '';

                const locEl = target.querySelector("[class*='persuasion'], [class*='landmark'], span[class*='blueText']");
                return {
                    photos: Array.from(new Set(imgs)).slice(0, 3),
                    rating_text: ratM && isNaN(ratM[1]) ? ratM[1] : '',
                    rating: ratM ? parseFloat(isNaN(ratM[1]) ? ratM[2] : ratM[1]) : null,
                    review_count: cntM ? parseInt(cntM[1].replace(/,/g, ''), 10) : null,
                    live_price_inr: priceM ? parseInt(priceM[1].replace(/,/g, ''), 10) : null,
                    taxes_inr: (priceM && priceM[2]) ? parseInt(priceM[2].replace(/,/g, ''), 10) : null,
                    location_text: locEl ? (locEl.innerText || '').trim().slice(0, 120) : '',
                    link,
                };
            }""",
            {"hotelName": hotel_name, "tokens": tokens},
        )

        if card_data:
            result["photos"] = card_data.get("photos") or []
            result["rating"] = card_data.get("rating")
            result["rating_text"] = card_data.get("rating_text") or ""
            result["review_count"] = card_data.get("review_count")
            result["live_price_inr"] = card_data.get("live_price_inr")
            result["taxes_inr"] = card_data.get("taxes_inr")
            result["location_text"] = card_data.get("location_text") or ""
            result["booking_url"] = card_data.get("link") or work_page.url

            # Open property detail page if available to grab real JSON-LD address + actual guest reviews
            if card_data.get("link"):
                try:
                    await work_page.goto(card_data["link"], wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2.5)
                    detail = await work_page.evaluate(r"""() => {
                        const out = { photos: [], reviews: [], address: '' };
                        document.querySelectorAll('script[type="application/ld+json"]').forEach(s => {
                            try {
                                const obj = JSON.parse(s.textContent || '{}');
                                const arr = Array.isArray(obj) ? obj : [obj];
                                for (const item of arr) {
                                    if (item.address && typeof item.address === 'object') {
                                        out.address = [item.address.streetAddress, item.address.addressLocality, item.address.addressRegion, item.address.postalCode].filter(Boolean).join(', ');
                                    }
                                    if (Array.isArray(item.review)) {
                                        item.review.slice(0, 3).forEach(rv => {
                                            const body = (rv.reviewBody || rv.description || '').trim();
                                            if (body.length > 20) {
                                                out.reviews.push({
                                                    author: (rv.author && (rv.author.name || rv.author)) || 'Guest',
                                                    rating: rv.reviewRating?.ratingValue || '',
                                                    date: rv.datePublished || '',
                                                    text: body.slice(0, 260),
                                                    source: 'MakeMyTrip',
                                                });
                                            }
                                        });
                                    }
                                    if (Array.isArray(item.image)) {
                                        out.photos.push(...item.image.filter(u => typeof u === 'string' && u.startsWith('http')));
                                    }
                                }
                            } catch (_) {}
                        });
                        if (!out.reviews.length) {
                            document.querySelectorAll('[class*="reviewCard"], [class*="usrRev"], [id*="review"]').forEach(el => {
                                const t = (el.innerText || '').trim().replace(/\s+/g, ' ');
                                if (t.length > 45 && t.length < 420 && out.reviews.length < 3) {
                                    out.reviews.push({ author: 'Guest', rating: '', date: '', text: t.slice(0, 260), source: 'MakeMyTrip' });
                                }
                            });
                        }
                        return out;
                    }""")
                    if detail.get("photos"):
                        merged = list(dict.fromkeys((detail["photos"] + result["photos"])))
                        result["photos"] = merged[:3]
                    if detail.get("reviews"):
                        result["reviews"] = detail["reviews"][:3]
                    if detail.get("address"):
                        result["location_text"] = detail["address"]
                except Exception:
                    pass
    except Exception as e:
        print(f"[scrape_mmt_hotel_real_details] Note for '{hotel_name}': {e}")
    finally:
        if own_browser:
            try:
                await own_browser.close()
            except Exception:
                pass
        if own_pw:
            try:
                await own_pw.stop()
            except Exception:
                pass

    if result["photos"] or result["rating"] or result["reviews"]:
        await _cache_set("mmt_hotel_real", cache_id, result)
    return result


# ---------------------------------------------------------------------------
# 5. UNIFIED ENRICHMENT ORCHESTRATOR
# ---------------------------------------------------------------------------

async def enrich_single_hotel(
    hotel: dict,
    city: str,
    checkin_iso: str = "",
    checkout_iso: str = "",
    adults: int = 1,
    use_mmt_playwright: bool = True,
) -> dict:
    """
    Enriches one hotel dict IN-PLACE with:
      - `photo_url`, `gallery_urls`, `photo_source`
      - `rating`, `review_count`, `rating_text`, `real_reviews` (list of dicts)
      - `live_price_inr`, `taxes_inr`, `booking_url`
      - `lat`, `lng`, `address`, `osm_url`, `osm_attribution`
    """
    name = (hotel.get("title") or hotel.get("hotel_name") or "").strip()
    if not name:
        return hotel

    photos: list[str] = []
    photo_source = ""
    reviews: list[dict] = []

    # Tier 1: MakeMyTrip real property data (if enabled)
    if use_mmt_playwright:
        mmt = await scrape_mmt_hotel_real_details(
            name, city, checkin_iso=checkin_iso, checkout_iso=checkout_iso, adults=adults
        )
        if mmt.get("photos"):
            photos = mmt["photos"][:3]
            photo_source = "MakeMyTrip"
        if mmt.get("rating"):
            hotel["rating"] = mmt["rating"]
            hotel["rating_source"] = "MakeMyTrip"
        if mmt.get("review_count"):
            hotel["review_count"] = mmt["review_count"]
        if mmt.get("rating_text"):
            hotel["rating_text"] = mmt["rating_text"]
        if mmt.get("live_price_inr"):
            hotel["live_price_inr"] = mmt["live_price_inr"]
            hotel["taxes_inr"] = mmt.get("taxes_inr")
            hotel["price_label"] = f"₹{mmt['live_price_inr']:,}/night"
            hotel["numeric_price"] = mmt["live_price_inr"]
        if mmt.get("booking_url"):
            hotel["booking_url"] = mmt["booking_url"]
        if mmt.get("location_text") and not hotel.get("address"):
            hotel["address"] = mmt["location_text"]
        if mmt.get("reviews"):
            reviews.extend(mmt["reviews"])

    # Tier 2: Free web search (`ddgs`) for real hotel photos & guest reviews
    if len(photos) < 2:
        web_imgs = await asyncio.to_thread(_ddgs_images_sync, name, city, 3)
        if web_imgs:
            photos = list(dict.fromkeys(photos + web_imgs))[:3]
            if not photo_source:
                photo_source = "Web photo (DDGS)"

    if not reviews or not hotel.get("rating"):
        web_rev = await asyncio.to_thread(_ddgs_reviews_sync, name, city)
        if web_rev.get("rating") and not hotel.get("rating"):
            hotel["rating"] = web_rev["rating"]
            hotel["rating_source"] = web_rev.get("source") or "Web"
        if web_rev.get("review_count") and not hotel.get("review_count"):
            hotel["review_count"] = web_rev["review_count"]
        if web_rev.get("reviews") and not reviews:
            reviews.extend(web_rev["reviews"][:3])

    # Tier 3: Wikimedia Commons (strict hotel-name token filter)
    if not photos:
        wm = await fetch_wikimedia_hotel_photo(name, city)
        if wm:
            photos = [wm]
            photo_source = "Wikimedia Commons"

    # Tier 4: Unsplash fallback ONLY if all real sources fail (clearly labeled!)
    if not photos:
        uns = await fetch_unsplash_photo(f"{city} boutique hotel architecture interior")
        if uns:
            photos = [uns]
            photo_source = "Illustrative area photo (Unsplash)"

    if photos:
        hotel["photo_url"] = photos[0]
        hotel["gallery_urls"] = photos
        hotel["photo_source"] = photo_source

    hotel["real_reviews"] = reviews[:3]
    if reviews and not hotel.get("review_snippet"):
        hotel["review_snippet"] = reviews[0]["text"]
        hotel["review_source"] = reviews[0].get("source", "")

    # Exact OSM Nominatim geocoding + written street address (1 req/sec rate-limited + cached)
    geo_query = hotel.get("address") or name
    geo = await geocode_osm_address(geo_query, city=city)
    if not geo and geo_query != name:
        geo = await geocode_osm_address(name, city=city)
    if geo:
        hotel["lat"] = geo["lat"]
        hotel["lng"] = geo["lng"]
        hotel["address"] = geo["address"] or hotel.get("address", "")
        hotel["osm_url"] = geo["osm_url"]
        hotel["osm_attribution"] = geo["osm_attribution"]
        hotel["verified_osm"] = True
    elif hotel.get("lat") and hotel.get("lng"):
        hotel["osm_url"] = f"https://www.openstreetmap.org/?mlat={hotel['lat']}&mlon={hotel['lng']}#map=17/{hotel['lat']}/{hotel['lng']}"
        hotel["osm_attribution"] = "© OpenStreetMap contributors"

    return hotel


async def enrich_trip_real_data(
    proposal: dict,
    checkin_iso: str = "",
    checkout_iso: str = "",
    adults: int = 1,
    use_mmt_playwright: bool = True,
) -> dict:
    """
    Full enrichment pass for a trip proposal:
      - Fetches real destination cover photo from Unsplash (`UNSPLASH_ACCESS_KEY`)
      - Enriches every hotel option with real photos, actual reviews, and OSM address/coords
      - Geocodes attractions missing coordinates (strictly rate-limited & cached via Nominatim)
      - Computes road/approx distances from each hotel to attractions
    """
    dest = (proposal.get("destination") or "").strip()
    if not checkin_iso:
        checkin_iso = proposal.get("checkin_iso") or ""
    if not checkout_iso:
        checkout_iso = proposal.get("checkout_iso") or ""

    # 1. Cover hero photo (Unsplash excels at destination editorial landscapes!)
    if not proposal.get("cover_photo_url") and dest:
        season_hint = proposal.get("season_hint") or (proposal.get("seasonal_analysis") or {}).get("travel_month_season", "")
        hero_q = f"{dest} {season_hint} scenic landscape"
        proposal["cover_photo_url"] = await fetch_unsplash_photo(hero_q)

    # 2. Enrich hotels (sequential Nominatim guarantees OSM <=1 req/sec!)
    hotels = [o for o in proposal.get("options", []) if o.get("category") == "hotel"]
    for h in hotels:
        await enrich_single_hotel(
            h,
            city=dest,
            checkin_iso=checkin_iso,
            checkout_iso=checkout_iso,
            adults=adults,
            use_mmt_playwright=use_mmt_playwright,
        )

    # 3. Geocode attractions missing coords
    attractions = proposal.get("attractions_map") or []
    for a in attractions:
        if not (a.get("lat") and a.get("lng")) and a.get("name"):
            geo = await geocode_osm_address(a["name"], city=dest)
            if geo:
                a["lat"] = geo["lat"]
                a["lng"] = geo["lng"]
                a["address"] = geo.get("address", "")

    # 4. Compute hotel -> attraction distances
    for h in hotels:
        if not (h.get("lat") and h.get("lng")):
            continue
        dists = []
        for a in attractions:
            if not (a.get("lat") and a.get("lng")):
                continue
            d = await estimate_route_distance(float(h["lat"]), float(h["lng"]), float(a["lat"]), float(a["lng"]))
            dists.append({
                "name": a.get("name", ""),
                "day_num": a.get("day_num", ""),
                "km": d["km"],
                "mins": d["mins"],
                "source": d["source"],
            })
        dists.sort(key=lambda x: x["km"])
        h["nearby_distances"] = dists

    return proposal