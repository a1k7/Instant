import asyncio
import re
from datetime import datetime, timedelta
from urllib.parse import quote
from zoneinfo import ZoneInfo
from playwright.async_api import Page
import json
IST = ZoneInfo("Asia/Kolkata")

# Common Indian railway station codes for reliable direct-listing fallback
# when MakeMyTrip's homepage React form fails to submit (e.g. stuck on Bhopal -> Pune).
PRIORITY_STATION_CODES = {
    "bhopal": ("BPL", "Bhopal"),
    "rani kamalapati": ("RKMP", "Bhopal"),
    "habibganj": ("RKMP", "Bhopal"),
    "indore": ("INDB", "Indore"),
    "delhi": ("NDLS", "Delhi"),
    "new delhi": ("NDLS", "Delhi"),
    "old delhi": ("DLI", "Delhi"),
    "hazrat nizamuddin": ("NZM", "Delhi"),
    "nizamuddin": ("NZM", "Delhi"),
    "kalka": ("KLK", "Kalka"),
    "chandigarh": ("CDG", "Chandigarh"),
    "ambala": ("UMB", "Ambala"),
    "shimla": ("SML", "Shimla"),
    "pathankot": ("PTK", "Pathankot"),
    "amritsar": ("ASR", "Amritsar"),
    "dehradun": ("DDN", "Dehradun"),
    "haridwar": ("HW", "Haridwar"),
    "rishikesh": ("YNRK", "Rishikesh"),
    "jaipur": ("JP", "Jaipur"),
    "mumbai": ("CSMT", "Mumbai"),
    "pune": ("PUNE", "Pune"),
    "bengaluru": ("SBC", "Bengaluru"),
    "bangalore": ("SBC", "Bengaluru"),
    "hyderabad": ("SC", "Hyderabad"),
    "chennai": ("MAS", "Chennai"),
    "kolkata": ("HWH", "Kolkata"),
    "ahmedabad": ("ADI", "Ahmedabad"),
    "lucknow": ("LKO", "Lucknow"),
    "varanasi": ("BSB", "Varanasi"),
    "agra": ("AGC", "Agra"),
    "goa": ("MAO", "Goa"),
    "madgaon": ("MAO", "Goa"),
    "kochi": ("ERS", "Kochi"),
    "ernakulam": ("ERS", "Kochi"),
    "patna": ("PNBE", "Patna"),
    "nagpur": ("NGP", "Nagpur"),
    "jabalpur": ("JBP", "Jabalpur"),
    "gwalior": ("GWL", "Gwalior"),
    "ujjain": ("UJN", "Ujjain"),
    "jammu": ("JAT", "Jammu"),
    "katra": ("SVDK", "Katra"),
}

def load_station_codes(json_path="railwayStationsList.json"):
    stations = {}
    with open(json_path, encoding="utf-8") as f:
        for row in json.load(f):
            code = row["stnCode"].strip().upper()
            name = row["stnName"].strip()
            city = row["stnCity"].strip()
            stations.setdefault(code.lower(), (code, city))
            stations.setdefault(name.lower(), (code, city))
            stations.setdefault(city.lower(), (code, city))

    # Ensure your curated hubs take precedence over generic city matches
    stations.update(PRIORITY_STATION_CODES)
    return stations
def resolve_station_code(city_or_station: str) -> tuple[str, str]:
    raw = (city_or_station or "").strip()
    low = raw.lower()
    # If caller already passed something like "NDLS"
    if re.fullmatch(r"[A-Za-z]{2,5}", raw) and raw.isupper():
        return raw, raw
    # Strip parenthetical notes like "New Delhi (Shatabdi Express)"
    cleaned = re.sub(r"\([^)]*\)", "", low).strip()
    for key, val in sorted(PRIORITY_STATION_CODES.items(), key=lambda kv: -len(kv[0])):
        if key in cleaned:
            return val
    return "", raw.title()


def mmt_build_train_listing_url(
    from_city: str,
    to_city: str,
    travel_iso: str,
    travel_class: str = "",
) -> str:
    """Builds MakeMyTrip's direct railways listing URL when station codes are known."""
    src_stn, src_city = resolve_station_code(from_city)
    dst_stn, dst_city = resolve_station_code(to_city)
    if not src_stn or not dst_stn or not travel_iso:
        return ""
    dt = datetime.strptime(travel_iso, "%Y-%m-%d")
    cls = "" if not travel_class or travel_class.upper() == "ALL" else travel_class.upper()
    return (
        f"https://www.makemytrip.com/railways/listing"
        f"?date={dt.strftime('%Y%m%d')}"
        f"&srcStn={quote(src_stn)}&srcCity={quote(src_city)}"
        f"&destStn={quote(dst_stn)}&destCity={quote(dst_city)}"
        f"&classCode={quote(cls)}"
    )


def parse_travel_date(raw_date: str) -> tuple[str, str, str]:
    """
    Timezone-safe (Asia/Kolkata) parser returning (DD-MM-YYYY, YYYY-MM-DD, DD MMM YYYY).
    Handles ISO, DD-MM-YYYY, DD MMM, and English/Hinglish relative terms ('kal', 'parso', 'aaj').
    """
    cleaned = (raw_date or "").strip()
    low = cleaned.lower()
    now = datetime.now(IST).replace(tzinfo=None)

    if low in ("today", "aaj", "tonight", "aaj raat", "aaj sham"):
        dt = now
    elif any(k in low for k in ("day after", "parso")):
        dt = now + timedelta(days=2)
    elif any(k in low for k in ("tomorrow", "kal", "kal raat", "kal subah", "kal sham")):
        dt = now + timedelta(days=1)
    else:
        dt = None
        for fmt in (
            "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y",
            "%d %b %Y", "%d %B %Y", "%d %b", "%d %B",
            "%b %d %Y", "%B %d %Y", "%a, %d %b %y", "%a, %d %b %Y",
        ):
            try:
                cand = datetime.strptime(cleaned, fmt)
                if cand.year == 1900:
                    year = now.year if (cand.month, cand.day) >= (now.month, now.day) else now.year + 1
                    cand = cand.replace(year=year)
                dt = cand
                break
            except ValueError:
                continue
        if dt is None:
            raise ValueError(f"Could not parse travel date: {raw_date!r}")

    return dt.strftime("%d-%m-%Y"), dt.strftime("%Y-%m-%d"), dt.strftime("%d %b %Y")


def mmt_context_kwargs() -> dict:
    return {
        "viewport": {"width": 1366, "height": 900},
        "locale": "en-IN",
        "timezone_id": "Asia/Kolkata",
        "user_agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
    }


async def mmt_apply_stealth(page: Page) -> None:
    await page.add_init_script("""
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        Object.defineProperty(navigator, 'languages', { get: () => ['en-IN', 'en'] });
    """)


# ---------------------------------------------------------------------------
# 0. GLOBAL HELPERS (Popups, Autosuggest, Month-Aware Calendar, Pay Verifier)
# ---------------------------------------------------------------------------

async def mmt_dismiss_popups(page: Page) -> None:
    """Closes login modal, promo banners, Myra floating bar, and tooltips."""
    selectors = [
        "span[data-cy='closeModal']",
        "span.commonModal__close",
        "button[aria-label='Close']",
        ".popupCloseIcon",
        "#webklipper-publisher-widget-container-notification-close-div",
        ".langCardClose",
        "img[alt='minimize']",
        "div.imageSlideContainer span.close",
        "button:has-text('Got it')",
        "button:has-text('GOT IT')",
        "span:has-text('Okay, got it')",
    ]
    for _ in range(2):
        for sel in selectors:
            try:
                loc = page.locator(sel).first
                if await loc.is_visible(timeout=300):
                    await loc.click(force=True)
                    await asyncio.sleep(0.15)
            except Exception:
                pass
        try:
            await page.keyboard.press("Escape")
        except Exception:
            pass
        await asyncio.sleep(0.15)

    try:
        await page.evaluate("""() => {
            document.querySelectorAll('.modalMain, .commonModal__backdrop, [data-cy="outsideModal"]').forEach(el => {
                el.style.display = 'none';
            });
            // Hide non-essential floating Ask Myra bottom overlay if it obscures listing cards
            document.querySelectorAll('[class*="myra"], [id*="myra"], [class*="chatbot"]').forEach(el => {
                const r = el.getBoundingClientRect();
                if (r.top > window.innerHeight * 0.72 && r.height < 140) {
                    el.style.pointerEvents = 'none';
                }
            });
        }""")
    except Exception:
        pass


async def _read_trigger_text(page: Page, selectors: list[str]) -> str:
    parts = []
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if await loc.count() > 0:
                tag = await loc.evaluate("el => el.tagName.toLowerCase()")
                val = (
                    (await loc.input_value(timeout=400)).strip()
                    if tag in ("input", "textarea")
                    else (await loc.inner_text(timeout=400)).strip()
                )
                if val:
                    parts.append(val)
        except Exception:
            continue
    return " | ".join(parts)


async def mmt_pick_autosuggest(page: Page, input_selector: str, query: str) -> bool:
    if not query:
        return False
    inp = page.locator(input_selector).first
    try:
        await inp.wait_for(state="visible", timeout=7000)
    except Exception:
        return False
    await inp.click(force=True)
    await inp.fill("")
    await inp.type(query, delay=50)
    await asyncio.sleep(1.8)

    q_low = query.strip().lower()
    tokens = [t for t in re.split(r"[,/\s]+", q_low) if len(t) >= 3][:3]
    clicked = await page.evaluate(
        r"""({qLow, tokens}) => {
            const listSels = [
                "ul.react-autosuggest__suggestions-list li",
                "li[role='option']",
                "div[class*='autoSuggest'] li",
                "div.hsw_autocomplePopup li",
                "p.searchedResult",
                "[data-testid*='autosuggest'] li",
            ];
            const items = [];
            for (const s of listSels) {
                for (const el of document.querySelectorAll(s)) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0) items.push(el);
                }
                if (items.length) break;
            }
            if (!items.length) return false;
            const exact = items.find(el => (el.innerText || '').toLowerCase().includes(qLow));
            const partial = !exact ? items.find(el => {
                const txt = (el.innerText || '').toLowerCase();
                return tokens.length && tokens.every(t => txt.includes(t));
            }) : null;
            const target = exact || partial || items[0];
            target.scrollIntoView({ block: 'nearest' });
            target.click();
            return true;
        }""",
        {"qLow": q_low, "tokens": tokens},
    )
    await asyncio.sleep(0.7)
    return bool(clicked)


async def _parse_displayed_calendar_months(page: Page) -> list[tuple[int, int]]:
    captions = await page.evaluate("""() => {
        const els = document.querySelectorAll(
            '.DayPicker-Caption, [class*="DayPicker-Caption"], [class*="monthHeader"], .rdp-caption_label'
        );
        return Array.from(els)
            .filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
            })
            .map(el => (el.innerText || '').trim());
    }""")
    parsed = []
    for cap in captions:
        norm = re.sub(r"([A-Za-z])(\d{4})", r"\1 \2", cap).strip()
        for fmt in ("%B %Y", "%b %Y", "%B %y", "%b %y"):
            try:
                d = datetime.strptime(re.sub(r"\s+", " ", norm), fmt)
                parsed.append((d.year, d.month))
                break
            except ValueError:
                continue
    return parsed


def _date_matches_text(text: str, dt: datetime) -> bool:
    if not text:
        return False
    t = " " + re.sub(r"\s+", " ", text.lower()) + " "
    d = str(dt.day)
    mon_short = dt.strftime("%b").lower()
    mon_full = dt.strftime("%B").lower()
    yr2 = dt.strftime("%y")
    yr4 = dt.strftime("%Y")
    patterns = [
        rf"\b0?{d}\s*(?:{mon_short}|{mon_full})\b",
        rf"\b(?:{mon_short}|{mon_full})\s*0?{d}\b",
        rf"\b0?{d}[-/](?:0?{dt.month}|{mon_short})[-/](?:{yr4}|{yr2})\b",
    ]
    return any(re.search(p, t) for p in patterns)


def _date_matches_url(url: str, dt: datetime) -> bool:
    if not url:
        return False
    u = url.lower()
    tokens = [
        dt.strftime("%Y-%m-%d"),
        dt.strftime("%d-%m-%Y"),
        dt.strftime("%d%m%Y"),
        dt.strftime("%m%d%Y"),
        dt.strftime("%Y%m%d"),
        f"{dt.day:02d}-{dt.month:02d}-{dt.year}",
    ]
    return any(tok.lower() in u for tok in tokens)


async def _ensure_calendar_open(page: Page, trigger_selectors: list[str]) -> bool:
    for _ in range(3):
        try:
            if await page.locator("div.DayPicker, .DayPicker-Months, [role='grid']").first.is_visible(timeout=500):
                return True
        except Exception:
            pass
        for sel in trigger_selectors:
            loc = page.locator(sel).first
            try:
                if await loc.is_visible(timeout=700):
                    await loc.click(force=True)
                    await asyncio.sleep(0.6)
                    break
            except Exception:
                continue
    try:
        return await page.locator("div.DayPicker, .DayPicker-Months, [role='grid']").first.is_visible(timeout=1200)
    except Exception:
        return False


async def mmt_select_date(
    page: Page,
    date_iso: str,
    verify_selectors: list[str] | None = None,
    is_checkout: bool = False,
) -> bool:
    """Month-aware MakeMyTrip calendar selector."""
    if not date_iso:
        return False
    dt = datetime.strptime(date_iso, "%Y-%m-%d")
    target_ym = (dt.year, dt.month)
    target_day = dt.day
    mon_short = dt.strftime("%b")
    mon_full = dt.strftime("%B")
    weekday_short = dt.strftime("%a")
    weekday_full = dt.strftime("%A")

    exact_labels = [
        dt.strftime("%a %b %d %Y"),
        f"{weekday_short} {mon_short} {target_day} {dt.year}",
        f"{weekday_short}, {mon_short} {target_day}, {dt.year}",
        f"{weekday_full}, {mon_full} {target_day}, {dt.year}",
        f"{target_day:02d} {mon_short} {dt.year}",
    ]

    for _ in range(14):
        clicked_label = await page.evaluate(
            r"""({exactLabels, monShort, monFull, targetDay, targetYear}) => {
                const isVisible = el => {
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                };
                const isEnabled = el => {
                    const cls = (el.className || '').toString().toLowerCase();
                    if (cls.includes('disabled') || cls.includes('outside')) return false;
                    if (el.getAttribute('aria-disabled') === 'true' || el.disabled) return false;
                    return true;
                };
                const cells = Array.from(document.querySelectorAll(
                    "div.DayPicker-Day, [role='gridcell'], button.rdp-day, [data-cy*='date']"
                )).filter(el => isVisible(el) && isEnabled(el));

                for (const lbl of exactLabels) {
                    const found = cells.find(el => (el.getAttribute('aria-label') || '').trim() === lbl);
                    if (found) {
                        found.scrollIntoView({ block: 'center' });
                        found.click();
                        return 'aria:' + lbl;
                    }
                }

                const reList = [
                    new RegExp(`\\b(?:${monShort}|${monFull})\\s+0?${targetDay},?\\s+${targetYear}\\b`, 'i'),
                    new RegExp(`\\b0?${targetDay}\\s+(?:${monShort}|${monFull}),?\\s+${targetYear}\\b`, 'i'),
                ];
                for (const el of cells) {
                    const aria = (el.getAttribute('aria-label') || '').trim();
                    if (aria && reList.some(r => r.test(aria))) {
                        el.scrollIntoView({ block: 'center' });
                        el.click();
                        return 'regex:' + aria;
                    }
                }

                const months = Array.from(document.querySelectorAll('.DayPicker-Month')).filter(isVisible);
                const capRe = new RegExp(`(?:${monShort}|${monFull})\\s*${targetYear}`, 'i');
                for (const m of months) {
                    const cap = (m.querySelector('.DayPicker-Caption')?.innerText || '').trim();
                    if (capRe.test(cap)) {
                        const dayCells = Array.from(m.querySelectorAll('.DayPicker-Day')).filter(el => isVisible(el) && isEnabled(el));
                        for (const dc of dayCells) {
                            const firstNum = (dc.innerText || '').trim().split(/\s+/)[0];
                            if (firstNum === String(targetDay)) {
                                dc.scrollIntoView({ block: 'center' });
                                dc.click();
                                return 'caption:' + cap + ' ' + firstNum;
                            }
                        }
                    }
                }
                return null;
            }""",
            {
                "exactLabels": exact_labels,
                "monShort": mon_short,
                "monFull": mon_full,
                "targetDay": target_day,
                "targetYear": dt.year,
            },
        )

        if clicked_label:
            await asyncio.sleep(0.6)
            if not verify_selectors or is_checkout:
                return True
            field_txt = await _read_trigger_text(page, verify_selectors)
            if not field_txt or _date_matches_text(field_txt, dt):
                return True
            for lbl in exact_labels:
                cell = page.locator(f"div.DayPicker-Day[aria-label='{lbl}']:not(.DayPicker-Day--outside)").first
                try:
                    if await cell.is_visible(timeout=400):
                        await cell.click()
                        await asyncio.sleep(0.5)
                        break
                except Exception:
                    continue
            field_txt = await _read_trigger_text(page, verify_selectors)
            if not field_txt or _date_matches_text(field_txt, dt):
                return True

        visible_months = await _parse_displayed_calendar_months(page)
        if not visible_months:
            await asyncio.sleep(0.45)
            continue

        min_ym, max_ym = min(visible_months), max(visible_months)
        if target_ym < min_ym:
            nav_sel = "span.DayPicker-NavButton--prev, button[aria-label='Previous Month']"
        elif target_ym > max_ym:
            nav_sel = "span.DayPicker-NavButton--next, button[aria-label='Next Month']"
        else:
            await asyncio.sleep(0.45)
            continue

        nav_btn = page.locator(nav_sel).first
        try:
            if await nav_btn.is_visible(timeout=600):
                await nav_btn.click(force=True)
                await asyncio.sleep(0.45)
            else:
                break
        except Exception:
            break

    return False


async def mmt_click_search_button(page: Page) -> None:
    search_selectors = [
        "#hsw_search_button",
        "#search_button",
        "a[data-cy='submit']",
        "button[data-cy='submit']",
        "button:has-text('SEARCH')",
        "a.primaryBtn:has-text('Search')",
        "a.primaryBtn:has-text('SEARCH')",
        "button.primaryBtn:has-text('SEARCH')",
    ]
    start_url = page.url
    for _ in range(2):
        clicked = False
        for sel in search_selectors:
            loc = page.locator(sel).first
            try:
                if await loc.is_visible(timeout=800):
                    await loc.click(force=True)
                    clicked = True
                    break
            except Exception:
                continue

        if clicked:
            try:
                await page.wait_for_url(
                    lambda u: u != start_url and not mmt_is_still_on_homepage(u),
                    timeout=9000,
                )
                await asyncio.sleep(3.0)
                return
            except Exception:
                try:
                    await page.keyboard.press("Escape")
                except Exception:
                    pass
                await asyncio.sleep(0.6)


def mmt_is_still_on_homepage(url: str) -> bool:
    u = (url or "").split("?")[0].rstrip("/").lower()
    homepages = {
        "https://www.makemytrip.com",
        "https://www.makemytrip.com/flights",
        "https://www.makemytrip.com/hotels",
        "https://www.makemytrip.com/railways",
        "https://www.makemytrip.com/bus-tickets",
        "https://www.makemytrip.com/cabs",
    }
    has_query = "?" in (url or "") and any(
        k in url.lower() for k in ("itinerary=", "checkin=", "date=", "from=", "srcstn=", "search", "fromcity=")
    )
    return (u in homepages) and not has_query


def mmt_is_listing_page(url: str) -> bool:
    u = (url or "").lower()
    return any(
        k in u for k in (
            "/listing", "/hotel-listing", "/flight/search",
            "/railways/listing", "/bus-tickets/search", "/cabs/listing",
        )
    )


def mmt_is_review_or_booking_page(url: str) -> bool:
    u = (url or "").lower()
    if mmt_is_listing_page(u) or mmt_is_still_on_homepage(u):
        return False
    return any(
        k in u for k in (
            "/review", "/booking", "/checkout", "/traveller",
            "/payment", "/cabs/review", "/hotels/review",
            "/railways/booking", "/flight/reviewdetails", "/bus-tickets/traveller",
        )
    )


async def mmt_detect_pay_button(page: Page, highlight: bool = True) -> dict:
    """
    READ-ONLY HARD-STOP VERIFIER.
    Detects whether a genuine Pay / Proceed-to-Pay button is present on a booking/review page.
    If highlight=True, scrolls it into view and applies a green dashed outline.
    NEVER clicks the Pay button.
    """
    on_review = mmt_is_review_or_booking_page(page.url)
    try:
        hit = await page.evaluate(
            r"""(highlight) => {
                const payRe = /\b(?:pay\s*now|proceed\s*to\s*pay|pay\s*&\s*book|pay\s*₹|continue\s*to\s*pay|complete\s*payment|make\s*payment|secure\s*pay)\b/i;
                const avoidRe = /\b(?:pay\s*at\s*hotel|zero\s*payment|book\s*with\s*₹\s*0|how\s*to\s*pay|emi)\b/i;
                const cands = Array.from(document.querySelectorAll("button, a, [role='button'], div[class*='btn']"));
                for (const el of cands) {
                    const r = el.getBoundingClientRect();
                    if (r.width < 60 || r.height < 28) continue;
                    const style = window.getComputedStyle(el);
                    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) continue;
                    const txt = (el.innerText || el.value || '').trim().replace(/\s+/g, ' ');
                    if (!txt || txt.length > 50) continue;
                    if (avoidRe.test(txt)) continue;
                    if (payRe.test(txt)) {
                        if (highlight) {
                            el.scrollIntoView({ block: 'center', behavior: 'instant' });
                            el.style.outline = '4px dashed #16a34a';
                            el.style.outlineOffset = '4px';
                            el.setAttribute('data-instinct-pay-stop', 'true');
                        }
                        return { found: true, label: txt, disabled: !!el.disabled };
                    }
                }
                return { found: false, label: '', disabled: false };
            }""",
            highlight,
        )
    except Exception:
        hit = {"found": False, "label": "", "disabled": False}

    ready = bool(hit.get("found")) and (on_review or "payment" in (page.url or "").lower())
    return {
        "on_review_page": on_review,
        "pay_button_found": bool(hit.get("found")),
        "pay_button_label": hit.get("label", ""),
        "pay_button_disabled": bool(hit.get("disabled")),
        "ready_for_payment": ready,
    }


async def mmt_verify_and_fix_results_date(
    page: Page,
    vertical: str,
    date_iso: str,
    checkout_iso: str = "",
) -> dict:
    dt = datetime.strptime(date_iso, "%Y-%m-%d")
    trigger_map = {
        "trains": ["#travelDate", "input[id*='travelDate']", "input[id*='date']", "div[data-cy='travelDate']"],
        "buses": ["#travelDate", "input[id*='travelDate']", "label[for='travelDate']"],
        "flights": ["#departure", "input[id*='departure']", "label[for='departure']"],
        "cabs": ["#departure", "#pickupDate", "input[id*='departure']", "input[id*='pickup']"],
        "hotels": ["#checkin", "input[id*='checkin']", "label[for='checkin']"],
    }
    t_sels = trigger_map.get(vertical, ["#travelDate", "#departure", "#checkin"])

    async def _check_match() -> tuple[bool, str]:
        url_ok = _date_matches_url(page.url, dt)
        box_txt = await _read_trigger_text(page, t_sels)
        if not box_txt:
            box_txt = await page.evaluate(r"""() => {
                const els = Array.from(document.querySelectorAll('div, span, p, input'));
                for (const el of els) {
                    const r = el.getBoundingClientRect();
                    if (r.top < 180 && r.height > 0 && r.height < 90) {
                        const t = (el.innerText || el.value || '').trim();
                        if (/(?:TRAVEL DATE|DEPART|CHECK-?IN|PICK-?UP DATE)/i.test(t) && t.length < 70) {
                            return t;
                        }
                    }
                }
                return '';
            }""")
        txt_ok = _date_matches_text(box_txt, dt)
        if url_ok or txt_ok:
            return True, re.sub(r"\s+", " ", box_txt or dt.strftime("%a, %d %b %y")).strip()
        return False, re.sub(r"\s+", " ", box_txt or "unknown").strip()

    matched, actual_txt = await _check_match()
    if matched:
        return {"date_verified": True, "actual_date_label": actual_txt}

    if vertical == "trains":
        chip_label = f"{dt.day} {dt.strftime('%b')}"
        chip_clicked = await page.evaluate(
            r"""(chipLbl) => {
                const re = new RegExp(`\\b${chipLbl}\\b`, 'i');
                for (const el of document.querySelectorAll('li, div, button, span, a')) {
                    const r = el.getBoundingClientRect();
                    if (r.top > 120 && r.top < 360 && r.width > 40 && r.width < 150) {
                        const t = (el.innerText || '').trim();
                        if (re.test(t) && t.length <= 18) {
                            el.click();
                            return true;
                        }
                    }
                }
                return false;
            }""",
            chip_label,
        )
        if chip_clicked:
            await asyncio.sleep(3.5)
            matched, actual_txt = await _check_match()
            if matched:
                return {"date_verified": True, "actual_date_label": actual_txt}

    try:
        opened = await _ensure_calendar_open(page, t_sels)
        if opened:
            picked = await mmt_select_date(page, date_iso, verify_selectors=t_sels)
            if vertical == "hotels" and checkout_iso and picked:
                await mmt_select_date(page, checkout_iso, is_checkout=True)
            if picked:
                await page.keyboard.press("Escape")
                await asyncio.sleep(0.3)
                await mmt_click_search_button(page)
                await asyncio.sleep(2.5)
                await mmt_dismiss_popups(page)
                matched, actual_txt = await _check_match()
    except Exception:
        pass

    return {"date_verified": matched, "actual_date_label": actual_txt}


# ---------------------------------------------------------------------------
# VAULT AUTOFILL (Trains / Hotels / Cabs / Flights / Buses — Stops Before Pay)
# ---------------------------------------------------------------------------

async def mmt_autofill_vault_details(
    page: Page,
    profile: dict,
    preferences: dict | None = None,
    vertical: str = "",
) -> dict:
    """
    Injects Vault traveler details locally (never sent to an LLM).
    Handles:
      - Hotels review page (First/Last Name, Email, Mobile, Title)
      - Cabs review page (Pickup Address/Landmark, Name, Gender, Email, Mobile)
      - Trains booking page (+ Add Traveller modal, Name, Age, Gender, Berth, Save, IRCTC username if saved, State, Email, Mobile)
      - Flights review page (+ Add New Adult, First/Last Name, Gender, Email, Mobile)
    Never fills government ID numbers (such as Aadhaar). Never clicks Pay.
    """
    if not profile:
        return {"filled_any": False, "irctc_id_required": False}
    prefs = preferences or {}
    berth_pref = (prefs.get("berth_preference") or ("Lower" if prefs.get("avoid_upper_berth") else "")).strip()
    travellers = profile.get("travellers") or [profile]
    phone = re.sub(r"\D", "", str(profile.get("phone") or ""))[-10:]
    email_addr = str(profile.get("email") or "").strip()
    state_name = str(profile.get("state") or "Madhya Pradesh").strip()
    pickup_address = str(prefs.get("pickup_address") or profile.get("pickup_address") or "").strip()
    irctc_user = str(profile.get("irctc_username") or "").strip()

    filled_any = False
    irctc_required = False

    async def _safe_fill(selector: str, value: str, idx: int = 0) -> bool:
        if not value:
            return False
        loc = page.locator(selector)
        try:
            cnt = await loc.count()
            if cnt == 0:
                return False
            target = loc.nth(min(idx, cnt - 1))
            if await target.is_visible(timeout=450):
                cur = (await target.input_value()).strip()
                if not cur:
                    await target.scroll_into_view_if_needed(timeout=1000)
                    await target.fill(value)
                    return True
        except Exception:
            pass
        return False

    try:
        # 1. Cabs pickup location / exact address
        if vertical == "cabs":
            if not pickup_address:
                pickup_address = str(prefs.get("default_city") or "Mall Road, Shimla").strip()
            for p_sel in (
                "input[placeholder*='pickup' i]",
                "input[placeholder*='location' i]",
                "input[placeholder*='address' i]",
                "input[id*='pickup' i]",
                "input[name*='pickup' i]",
            ):
                if await _safe_fill(p_sel, pickup_address):
                    await asyncio.sleep(1.0)
                    first_opt = page.locator("ul[role='listbox'] li, div[class*='suggest'] li, li[role='option']").first
                    try:
                        if await first_opt.is_visible(timeout=800):
                            await first_opt.click(force=True)
                    except Exception:
                        pass
                    filled_any = True
                    break

        # 2. Check for IRCTC Username field/modal on trains
        if vertical == "trains":
            irctc_in = page.locator(
                "input[placeholder*='IRCTC' i], input[name*='irctc' i], input[id*='irctc' i]"
            ).first
            try:
                if await irctc_in.is_visible(timeout=700):
                    if irctc_user:
                        await irctc_in.fill(irctc_user)
                        filled_any = True
                    elif not (await irctc_in.input_value()).strip():
                        irctc_required = True
            except Exception:
                pass

        # 3. Expand & fill travellers
        for idx, tr in enumerate(travellers[:4]):
            # MakeMyTrip Trains/Flights often hide inputs behind "+ Add Traveller" / "+ Add New Adult"
            add_btn_sel = (
                "button:has-text('Add Traveller'), a:has-text('Add Traveller'), span:has-text('Add Traveller'), "
                "button:has-text('ADD NEW ADULT'), a:has-text('ADD NEW ADULT'), span:has-text('ADD NEW ADULT'), "
                "button:has-text('Add New'), div[role='button']:has-text('Add Traveller')"
            )
            add_btn = page.locator(add_btn_sel).first
            try:
                if await add_btn.is_visible(timeout=700):
                    await add_btn.scroll_into_view_if_needed(timeout=1000)
                    await add_btn.click(force=True)
                    await asyncio.sleep(0.8)
            except Exception:
                pass

            full_name = str(tr.get("full_name") or "").strip()
            parts = full_name.split(" ", 1)
            first_name = parts[0] if parts else ""
            last_name = parts[1] if len(parts) > 1 else parts[0]
            age = str(tr.get("age") or "24").strip()
            gender = str(tr.get("gender") or "Male").strip().title()
            tr_berth = str(tr.get("berth_preference") or berth_pref).strip()

            # Check Title dropdown (Mr / Ms / Mrs) on Hotels & Flights
            title_val = "Mr" if gender == "Male" else "Ms"
            try:
                title_sel = page.locator("select[id*='title' i], select[name*='title' i]").nth(idx)
                if await title_sel.is_visible(timeout=350):
                    await title_sel.select_option(label=title_val)
                    filled_any = True
            except Exception:
                pass

            if await _safe_fill("input[placeholder*='First Name' i], input[placeholder*='First &' i], input[name*='firstName' i], input[name*='fName' i], input[id*='fName' i]", first_name, idx):
                filled_any = True
            if await _safe_fill("input[placeholder*='Last Name' i], input[name*='lastName' i], input[name*='lName' i], input[id*='lName' i]", last_name, idx):
                filled_any = True
            if await _safe_fill("input[placeholder*='Full Name' i], input[placeholder*='Enter Name' i], input[placeholder*='Name as on' i], input[placeholder*='Type here' i], input[name='name' i], input[name*='fullName' i]", full_name, idx):
                filled_any = True
            if await _safe_fill("input[placeholder*='Age' i], input[placeholder*='eg.' i], input[name*='age' i], input[id*='age' i]", age, idx):
                filled_any = True

            if gender in ("Male", "Female"):
                for g_sel in (
                    f"label:text-is('{gender}')",
                    f"span:text-is('{gender}')",
                    f"button:text-is('{gender}')",
                    f"div[role='radio']:has-text('{gender}')",
                    f"div:text-is('{gender}')",
                ):
                    loc = page.locator(g_sel)
                    try:
                        cnt = await loc.count()
                        if cnt > 0:
                            target = loc.nth(min(idx, cnt - 1))
                            if await target.is_visible(timeout=400):
                                await target.click(force=True)
                                filled_any = True
                                break
                    except Exception:
                        pass

            # Berth preference (Trains)
            if tr_berth and vertical == "trains":
                try:
                    berth_dd = page.locator(
                        "select[name*='berth' i], select[id*='berth' i], div:has-text('Berth Preference')"
                    ).first
                    if await berth_dd.is_visible(timeout=500):
                        tag = await berth_dd.evaluate("el => el.tagName.toLowerCase()")
                        if tag == "select":
                            await berth_dd.select_option(label=tr_berth)
                        else:
                            await berth_dd.click(force=True)
                            await asyncio.sleep(0.3)
                            opt = page.locator(f"li:has-text('{tr_berth}'), div:text-is('{tr_berth}')").first
                            if await opt.is_visible(timeout=400):
                                await opt.click(force=True)
                        filled_any = True
                except Exception:
                    pass

            # If modal Save button appeared (Trains Add Traveller modal), click Save
            if vertical in ("trains", "flights"):
                save_btn = page.locator(
                    "button:text-is('Save'), button:text-is('SAVE'), button:has-text('Add Traveller'):not(:has-text('+')), button:has-text('CONFIRM')"
                ).last
                try:
                    if await save_btn.is_visible(timeout=500):
                        txt_s = (await save_btn.inner_text()).strip().lower()
                        if "pay" not in txt_s and "book" not in txt_s:
                            await save_btn.click(force=True)
                            await asyncio.sleep(0.6)
                except Exception:
                    pass

        # 4. Contact Email & Mobile
        if await _safe_fill("input[type='email'], input[placeholder*='Email' i], input[name*='email' i], input[id*='email' i], #email", email_addr):
            filled_any = True
        if await _safe_fill("input[type='tel'], input[placeholder*='Mobile' i], input[placeholder*='Phone' i], input[placeholder*='Contact' i], input[name*='mobile' i], input[name*='phone' i], input[id*='mobile' i], #mNo", phone):
            filled_any = True

        # 5. Billing State (required on MakeMyTrip Flights/Trains/Hotels GST section)
        if state_name:
            try:
                state_in = page.locator("input[placeholder*='state' i], input[id*='state' i], select[name*='state' i]").first
                if await state_in.is_visible(timeout=500):
                    tag = await state_in.evaluate("el => el.tagName.toLowerCase()")
                    if tag == "select":
                        await state_in.select_option(label=state_name)
                    elif not (await state_in.input_value()).strip():
                        await state_in.click(force=True)
                        await asyncio.sleep(0.3)
                        opt = page.locator(f"li:has-text('{state_name}'), div[role='option']:has-text('{state_name}')").first
                        if await opt.is_visible(timeout=500):
                            await opt.click(force=True)
                    filled_any = True
            except Exception:
                pass

        # 6. Check mandatory Terms / GST confirmation checkbox ONLY (never auto-buy insurance)
        try:
            tnc_cb = page.locator("input[type='checkbox'][id*='confirm' i], input[type='checkbox'][name*='terms' i]").first
            if await tnc_cb.is_visible(timeout=400) and not await tnc_cb.is_checked():
                await tnc_cb.check(force=True)
        except Exception:
            pass

        await asyncio.sleep(0.7)
    except Exception as e:
        print(f"[mmt_vault_fill:{vertical}] Note: {e}")

    return {"filled_any": filled_any, "irctc_id_required": irctc_required}


# ---------------------------------------------------------------------------
# 1. FLIGHTS
# ---------------------------------------------------------------------------

async def mmt_flight_search(
    page: Page,
    from_city: str,
    to_city: str,
    departure_iso: str,
    return_iso: str = "",
    trip_type: str = "one_way",
    adults: int = 1,
    children: int = 0,
    travel_class: str = "",
) -> dict:
    await page.goto("https://www.makemytrip.com/flights/", wait_until="domcontentloaded")
    await asyncio.sleep(2.4)
    await mmt_dismiss_popups(page)
    await page.evaluate("window.scrollTo(0, 0)")

    trip_map = {"one_way": "li[data-cy='oneWayTrip']", "round_trip": "li[data-cy='roundTrip']"}
    if trip_type in trip_map:
        try:
            await page.locator(trip_map[trip_type]).first.click(force=True)
        except Exception:
            pass

    await page.locator("#fromCity, label[for='fromCity']").first.click(force=True)
    await asyncio.sleep(0.5)
    await mmt_pick_autosuggest(page, "input[placeholder*='From' i], input.react-autosuggest__input", from_city)

    await page.locator("#toCity, label[for='toCity']").first.click(force=True)
    await asyncio.sleep(0.5)
    await mmt_pick_autosuggest(page, "input[placeholder*='To' i], input.react-autosuggest__input", to_city)

    dep_triggers = ["label[for='departure']", "#departure"]
    await _ensure_calendar_open(page, dep_triggers)
    picked = await mmt_select_date(page, departure_iso, verify_selectors=dep_triggers)
    if not picked:
        await _ensure_calendar_open(page, dep_triggers)
        await mmt_select_date(page, departure_iso, verify_selectors=dep_triggers)

    if return_iso:
        ret_triggers = ["div[data-cy='returnArea']", "label[for='return']", "#return"]
        await _ensure_calendar_open(page, ret_triggers)
        await mmt_select_date(page, return_iso, verify_selectors=ret_triggers, is_checkout=True)

    if adults != 1 or children > 0 or travel_class:
        try:
            await page.locator("label[for='travellers']").first.click(force=True)
            await asyncio.sleep(0.4)
            await page.locator(f"li[data-cy='adults-{max(1, min(9, adults))}']").first.click(force=True)
            if children > 0:
                await page.locator(f"li[data-cy='children-{min(6, children)}']").first.click(force=True)
            if travel_class:
                cls_loc = page.locator(f"li:text-is('{travel_class}')").first
                if await cls_loc.is_visible(timeout=400):
                    await cls_loc.click(force=True)
            await page.locator("button[data-cy='travellerApplyBtn']").first.click(force=True)
        except Exception:
            pass

    await mmt_click_search_button(page)
    await mmt_dismiss_popups(page)
    ver = await mmt_verify_and_fix_results_date(page, "flights", departure_iso, return_iso)
    return {"url": page.url, **ver}


# ---------------------------------------------------------------------------
# 2. HOTELS (Fixed solo-adult selector!)
# ---------------------------------------------------------------------------

async def mmt_hotel_search(
    page: Page,
    city_or_hotel: str,
    checkin_iso: str,
    checkout_iso: str,
    rooms: int = 1,
    adults: int = 1,
) -> dict:
    await page.goto("https://www.makemytrip.com/hotels/", wait_until="domcontentloaded")
    await asyncio.sleep(2.4)
    await mmt_dismiss_popups(page)
    await page.evaluate("window.scrollTo(0, 0)")

    await page.locator("#city, label[for='city'], input[data-cy='city']").first.click(force=True)
    await asyncio.sleep(0.6)
    await mmt_pick_autosuggest(
        page,
        "input[placeholder*='Where do you want to stay' i], input[title*='Where do you want to stay' i], input.react-autosuggest__input",
        city_or_hotel,
    )

    ci_triggers = ["#checkin", "label[for='checkin']"]
    await _ensure_calendar_open(page, ci_triggers)
    picked_in = await mmt_select_date(page, checkin_iso, verify_selectors=ci_triggers)
    if not picked_in:
        await _ensure_calendar_open(page, ci_triggers)
        await mmt_select_date(page, checkin_iso, verify_selectors=ci_triggers)
    await mmt_select_date(page, checkout_iso, is_checkout=True)

    # Set exact rooms & adults (fixes default '1 Room, 2 Adults' when solo!)
    try:
        guest_lbl = page.locator("#guest, label[for='guest'], [data-cy='guest']").first
        if not await page.locator("div.rmsGst, [data-testid='room_count']").first.is_visible(timeout=500):
            if await guest_lbl.is_visible(timeout=700):
                await guest_lbl.click(force=True)
                await asyncio.sleep(0.5)

        for label_txt, testid, target_val in (
            ("Room", "room_count", max(1, int(rooms))),
            ("Adult", "adult_count", max(1, int(adults))),
        ):
            # Variant A: new MMT data-testid dropdown
            set_ok = False
            dd_a = page.locator(f"[data-testid='{testid}']").first
            try:
                if await dd_a.is_visible(timeout=400):
                    await dd_a.click(force=True)
                    await asyncio.sleep(0.3)
                    opt = page.locator(f"ul[class*='gstSlct__list'] li:text-is('{target_val}'), li[data-cy*='{target_val}']").first
                    if await opt.is_visible(timeout=400):
                        await opt.click(force=True)
                        set_ok = True
            except Exception:
                pass
            if set_ok:
                continue

            # Variant B: row-based gstSlct dropdown
            row = page.locator(f"div.rmsGst__row:has-text('{label_txt}')").first
            try:
                if await row.is_visible(timeout=500):
                    counter = row.locator("div.gstSlct, div.gstSlct__text, button, [role='combobox']").first
                    await counter.click(force=True)
                    await asyncio.sleep(0.3)
                    opt = page.locator(f"ul.gstSlct__list li:text-is('{target_val}'), li[role='option']:text-is('{target_val}')").first
                    if await opt.is_visible(timeout=500):
                        await opt.click(force=True)
            except Exception:
                pass
    except Exception as e:
        print(f"[mmt_hotel_search] Guest count note: {e}")

    apply_btn = page.locator("button[data-cy='submitGuest'], button:has-text('APPLY'), button:has-text('Apply')").first
    try:
        if await apply_btn.is_visible(timeout=700):
            await apply_btn.click(force=True)
            await asyncio.sleep(0.6)
    except Exception:
        pass

    await mmt_click_search_button(page)
    await mmt_dismiss_popups(page)
    ver = await mmt_verify_and_fix_results_date(page, "hotels", checkin_iso, checkout_iso)
    return {"url": page.url, **ver}


# ---------------------------------------------------------------------------
# 3. BUSES
# ---------------------------------------------------------------------------

async def mmt_bus_search(
    page: Page,
    from_city: str,
    to_city: str,
    travel_iso: str,
) -> dict:
    await page.goto("https://www.makemytrip.com/bus-tickets/", wait_until="domcontentloaded")
    await asyncio.sleep(2.4)
    await mmt_dismiss_popups(page)
    await page.evaluate("window.scrollTo(0, 0)")

    await page.locator("#fromCity, label[for='fromCity']").first.click(force=True)
    await asyncio.sleep(0.6)
    await mmt_pick_autosuggest(page, "input[placeholder*='From' i], input.react-autosuggest__input", from_city)

    await page.locator("#toCity, label[for='toCity']").first.click(force=True)
    await asyncio.sleep(0.6)
    await mmt_pick_autosuggest(page, "input[placeholder*='To' i], input.react-autosuggest__input", to_city)

    dt_triggers = ["#travelDate", "label[for='travelDate']"]
    await _ensure_calendar_open(page, dt_triggers)
    picked = await mmt_select_date(page, travel_iso, verify_selectors=dt_triggers)
    if not picked:
        await _ensure_calendar_open(page, dt_triggers)
        await mmt_select_date(page, travel_iso, verify_selectors=dt_triggers)

    await mmt_click_search_button(page)
    await mmt_dismiss_popups(page)
    ver = await mmt_verify_and_fix_results_date(page, "buses", travel_iso)
    return {"url": page.url, **ver}


# ---------------------------------------------------------------------------
# 4. CABS (Outstation OR Hourly Rentals + Package chip selection)
# ---------------------------------------------------------------------------

async def mmt_select_cab_package(page: Page, cab_package: str = "8 Hour") -> bool:
    """Clicks e.g. '8 Hour-80 Kms' or '4 Hour-40 Kms' tab on MMT Rentals listing page."""
    if not cab_package:
        return False
    m_hr = re.search(r"(\d+)\s*(?:hr|hour)", cab_package, re.I)
    if not m_hr:
        return False
    hr = m_hr.group(1)
    try:
        clicked = await page.evaluate(
            r"""(hr) => {
                const re = new RegExp(`^\\s*${hr}\\s*(?:hour|hr)s?[-\\s]+\\d+\\s*kms?`, 'i');
                for (const el of document.querySelectorAll('a, li, button, span, div')) {
                    const r = el.getBoundingClientRect();
                    if (r.top < 120 || r.top > 340 || r.height > 70 || r.width < 50) continue;
                    const t = (el.innerText || '').trim();
                    if (re.test(t) && t.length < 30) {
                        el.scrollIntoView({ inline: 'center', block: 'nearest' });
                        el.click();
                        return true;
                    }
                }
                return false;
            }""",
            hr,
        )
        if clicked:
            await asyncio.sleep(2.0)
        return bool(clicked)
    except Exception:
        return False


async def mmt_cab_search(
    page: Page,
    from_city: str,
    to_city: str,
    departure_iso: str,
    trip_type: str = "outstation_one_way",
    return_iso: str = "",
    cab_package: str = "8 Hour-80 Kms",
) -> dict:
    await page.goto("https://www.makemytrip.com/cabs/", wait_until="domcontentloaded")
    await asyncio.sleep(2.4)
    await mmt_dismiss_popups(page)
    await page.evaluate("window.scrollTo(0, 0)")
    await asyncio.sleep(0.4)

    if not to_city or from_city.strip().lower() == to_city.strip().lower():
        trip_type = "hourly"

    trip_labels = {
        "outstation_one_way": "Outstation One-Way",
        "outstation_round_trip": "Outstation Round-Trip",
        "airport": "Airport Transfers",
        "hourly": "Hourly Rentals",
    }
    lbl = trip_labels.get(trip_type, "Outstation One-Way")
    try:
        await page.locator(f"li:has-text('{lbl}'), label:has-text('{lbl}')").first.click(force=True)
        await asyncio.sleep(0.5)
    except Exception:
        pass

    await page.locator("#fromCity, label[for='fromCity']").first.click(force=True)
    await asyncio.sleep(0.6)
    await mmt_pick_autosuggest(
        page,
        "input[placeholder*='From' i], input[placeholder*='Pickup' i], input.react-autosuggest__input",
        from_city,
    )

    if trip_type != "hourly" and to_city:
        await page.locator("#toCity, label[for='toCity']").first.click(force=True)
        await asyncio.sleep(0.6)
        await mmt_pick_autosuggest(page, "input[placeholder*='To' i], input.react-autosuggest__input", to_city)

    dt_triggers = ["#departure", "label[for='departure']", "#pickupDate", "label[for='pickupDate']"]
    await _ensure_calendar_open(page, dt_triggers)
    picked = await mmt_select_date(page, departure_iso, verify_selectors=dt_triggers)
    if not picked:
        await _ensure_calendar_open(page, dt_triggers)
        await mmt_select_date(page, departure_iso, verify_selectors=dt_triggers)

    if return_iso and trip_type == "outstation_round_trip":
        ret_triggers = ["#return", "label[for='return']"]
        await _ensure_calendar_open(page, ret_triggers)
        await mmt_select_date(page, return_iso, verify_selectors=ret_triggers, is_checkout=True)

    await mmt_click_search_button(page)
    await mmt_dismiss_popups(page)
    ver = await mmt_verify_and_fix_results_date(page, "cabs", departure_iso, return_iso)
    if trip_type == "hourly" and cab_package:
        await mmt_select_cab_package(page, cab_package)
    return {"url": page.url, **ver}


# ---------------------------------------------------------------------------
# 5. TRAINS (UI Search + Verified Direct Listing URL Fallback!)
# ---------------------------------------------------------------------------

async def mmt_train_search(
    page: Page,
    from_city: str,
    to_city: str,
    travel_iso: str,
    travel_class: str = "ALL",
    quota: str = "",
) -> dict:
    await page.goto("https://www.makemytrip.com/railways/", wait_until="domcontentloaded")
    await asyncio.sleep(2.4)
    await mmt_dismiss_popups(page)
    await page.evaluate("window.scrollTo(0, 0)")

    # Attempt UI search first
    try:
        await page.locator("#fromCity, label[for='fromCity']").first.click(force=True)
        await asyncio.sleep(0.6)
        from_ok = await mmt_pick_autosuggest(page, "input[placeholder*='From' i], input.react-autosuggest__input", from_city)

        await page.locator("#toCity, label[for='toCity']").first.click(force=True)
        await asyncio.sleep(0.6)
        to_ok = await mmt_pick_autosuggest(page, "input[placeholder*='To' i], input.react-autosuggest__input", to_city)

        if from_ok and to_ok:
            dt_triggers = ["#travelDate", "label[for='travelDate']"]
            await _ensure_calendar_open(page, dt_triggers)
            picked = await mmt_select_date(page, travel_iso, verify_selectors=dt_triggers)
            if not picked:
                await _ensure_calendar_open(page, dt_triggers)
                await mmt_select_date(page, travel_iso, verify_selectors=dt_triggers)

            try:
                if travel_class and travel_class.upper() != "ALL":
                    cls_opt = page.locator(
                        f"ul.travelForPopup li[data-cy='{travel_class.upper()}'], ul.travelForPopup li:has-text('{travel_class.upper()}')"
                    ).first
                    if await cls_opt.is_visible(timeout=700):
                        await cls_opt.click(force=True)
                else:
                    all_cls = page.locator("ul.travelForPopup li:has-text('All Class'), li[data-cy='ALL']").first
                    if await all_cls.is_visible(timeout=700):
                        await all_cls.click(force=True)
                    else:
                        await page.keyboard.press("Escape")
            except Exception:
                pass
            await asyncio.sleep(0.4)
            await mmt_click_search_button(page)
            await mmt_dismiss_popups(page)
    except Exception as e:
        print(f"[mmt_train_search] UI flow note: {e}")

    # Direct listing URL fallback (solves 'stuck on Bhopal -> Pune 25 Dec' homepage failure!)
    if mmt_is_still_on_homepage(page.url):
        direct_url = mmt_build_train_listing_url(from_city, to_city, travel_iso, travel_class)
        if direct_url:
            print(f"[mmt_train_search] Using direct listing URL fallback: {direct_url}")
            await page.goto(direct_url, wait_until="domcontentloaded")
            await asyncio.sleep(3.5)
            await mmt_dismiss_popups(page)

    ver = await mmt_verify_and_fix_results_date(page, "trains", travel_iso)

    if quota:
        try:
            q_loc = page.locator(f"label:has-text('{quota}'), div:has-text('{quota}') input[type='checkbox']").first
            if await q_loc.is_visible(timeout=800):
                await q_loc.click(force=True)
                await asyncio.sleep(1.5)
        except Exception:
            pass

    return {"url": page.url, **ver}


# ---------------------------------------------------------------------------
# 6. TARGET-AWARE OPTION SELECTION & VAULT AUTOFILL (Hard-Stop at Pay!)
# ---------------------------------------------------------------------------

async def _switch_if_new_tab(context, current_page: Page, pages_before: int) -> Page:
    await asyncio.sleep(2.5)
    if len(context.pages) > pages_before:
        new_p = context.pages[-1]
        try:
            await new_p.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:
            pass
        await new_p.bring_to_front()
        await asyncio.sleep(2.0)
        await mmt_dismiss_popups(new_p)
        return new_p
    return current_page


async def mmt_select_option_and_fill_vault(
    page: Page,
    vertical: str,
    profile: dict,
    selected_option: dict | None = None,
    preferences: dict | None = None,
) -> dict:
    """
    Clicks the ACTUAL hotel title / room, SELECT CAB button, train class tile,
    or flight fare -> fills Vault traveller details locally -> scrolls to Pay button -> HARD STOPS.
    """
    await mmt_dismiss_popups(page)
    context = page.context
    active_page = page
    opt = selected_option or {}
    prefs = preferences or {}
    avoid_upper = bool(prefs.get("avoid_upper_berth") or (str(prefs.get("berth_preference", "")).lower() == "lower"))
    max_price = prefs.get("max_price_inr")
    selected_matched = False

    if mmt_is_still_on_homepage(active_page.url):
        return {
            "page": active_page,
            "url": active_page.url,
            "selected_matched": False,
            "vault_filled": False,
            "ready_for_payment": False,
            "irctc_id_required": False,
            "pay_button_label": "",
            "stuck_on_homepage": True,
        }

    try:
        # ---------------- HOTELS ----------------
        if vertical == "hotels":
            pages_before = len(context.pages)
            target_name = (opt.get("hotel_name") or opt.get("title") or "").strip().lower()
            name_tokens = [w for w in re.split(r"[^a-z0-9]+", target_name) if len(w) >= 3 and w not in ("hotel", "the", "resort", "shimla", "manali", "and")][:3]

            # Click the ACTUAL hotel title element (never carousel/heart/outer padding!)
            clicked_info = await active_page.evaluate(
                r"""({targetName, tokens}) => {
                    const cards = Array.from(document.querySelectorAll(".listingRowOuter, [id^='Listing_hotel_'], div[data-testid='hotel-card']"));
                    let chosenCard = null;
                    if (targetName) {
                        chosenCard = cards.find(c => (c.innerText || '').toLowerCase().includes(targetName.slice(0, 18)));
                    }
                    if (!chosenCard && tokens.length) {
                        chosenCard = cards.find(c => {
                            const t = (c.innerText || '').toLowerCase();
                            return tokens.every(tok => t.includes(tok));
                        });
                    }
                    const card = chosenCard || cards[0];
                    if (!card) return { ok: false, matched: false };
                    card.scrollIntoView({ block: 'center' });
                    // Prefer the exact hotel title text element / link
                    const titleEl = card.querySelector(
                        "p[id*='hlistpg_hotel_name'], span[id^='htl_id_seo_'], [data-testid='hotel-name'], a[href*='hotel-details'], h2, p.latoBlack, span.wordBreak"
                    ) || card;
                    titleEl.click();
                    return { ok: true, matched: !!chosenCard };
                }""",
                {"targetName": target_name, "tokens": name_tokens},
            )
            selected_matched = bool(clicked_info.get("matched"))
            active_page = await _switch_if_new_tab(context, active_page, pages_before)

            # Fallback if JS click didn't trigger navigation on React link
            if mmt_is_listing_page(active_page.url):
                title_loc = active_page.locator("p[id*='hlistpg_hotel_name'], span[id^='htl_id_seo_'], p.latoBlack.font22").first
                try:
                    if await title_loc.is_visible(timeout=2000):
                        pages_before = len(context.pages)
                        await title_loc.scroll_into_view_if_needed()
                        await title_loc.click()
                        active_page = await _switch_if_new_tab(context, active_page, pages_before)
                except Exception:
                    pass

            # On Hotel Details page -> open room selection & click BOOK THIS NOW / SELECT ROOM
            await asyncio.sleep(2.5)
            await mmt_dismiss_popups(active_page)
            for _ in range(3):
                if mmt_is_review_or_booking_page(active_page.url):
                    break
                clicked_room_btn = False
                for btn_sel in (
                    "button:has-text('BOOK THIS NOW')",
                    "a:has-text('BOOK THIS NOW')",
                    "span:has-text('BOOK THIS NOW')",
                    "button:has-text('SELECT ROOM')",
                    "a:has-text('SELECT ROOM')",
                    "button:has-text('Book Now')",
                    "button:has-text('VIEW ROOMS')",
                    "a:has-text('VIEW ROOMS')",
                    "a:has-text('CHOOSE ROOM')",
                ):
                    btn = active_page.locator(btn_sel).first
                    try:
                        if await btn.count() > 0:
                            await btn.scroll_into_view_if_needed(timeout=1500)
                            if await btn.is_visible(timeout=1200):
                                pages_before = len(context.pages)
                                await btn.click(force=True)
                                clicked_room_btn = True
                                active_page = await _switch_if_new_tab(context, active_page, pages_before)
                                await asyncio.sleep(2.5)
                                break
                    except Exception:
                        continue
                if not clicked_room_btn:
                    await active_page.mouse.wheel(0, 700)
                    await asyncio.sleep(1.2)

        # ---------------- CABS (Fixed 'SELECT CAB' matching!) ----------------
        elif vertical == "cabs":
            target_car = (opt.get("provider_and_car") or opt.get("title") or "").strip().lower()
            car_tokens = [
                w for w in re.split(r"[^a-z0-9]+", target_car)
                if w in ("dzire", "etios", "wagonr", "swift", "innova", "crysta", "ertiga", "sedan", "suv", "hatchback", "xylo", "aura", "verna")
            ]
            # Wait for cab listing cards to render
            try:
                await active_page.locator("button:has-text('SELECT CAB'), a:has-text('SELECT CAB'), span:has-text('SELECT CAB')").first.wait_for(state="visible", timeout=7000)
            except Exception:
                pass

            pages_before = len(context.pages)
            clicked_cab = await active_page.evaluate(
                r"""({tokens}) => {
                    const isSelectBtn = el => /\b(?:select\s*cab|book\s*now|select\s*car)\b/i.test((el.innerText || '').trim());
                    const btns = Array.from(document.querySelectorAll('button, a, div[role="button"], span'))
                        .filter(el => {
                            const r = el.getBoundingClientRect();
                            return r.width > 40 && r.height > 20 && isSelectBtn(el) && (el.innerText || '').trim().length < 24;
                        });
                    if (!btns.length) return { ok: false, matched: false };
                    let chosen = null;
                    if (tokens.length) {
                        for (const btn of btns) {
                            let card = btn;
                            for (let i = 0; i < 7 && card.parentElement; i++) {
                                card = card.parentElement;
                                if ((card.innerText || '').length > 1200) break;
                            }
                            const txt = (card.innerText || '').toLowerCase();
                            if (tokens.some(t => txt.includes(t))) {
                                chosen = btn;
                                break;
                            }
                        }
                    }
                    const target = chosen || btns[0];
                    target.scrollIntoView({ block: 'center' });
                    target.click();
                    return { ok: true, matched: !!chosen };
                }""",
                {"tokens": car_tokens},
            )
            selected_matched = bool(clicked_cab.get("matched"))
            active_page = await _switch_if_new_tab(context, active_page, pages_before)

            # Playwright native fallback click if JS click missed React handler
            if mmt_is_listing_page(active_page.url):
                sel_loc = active_page.locator("button:has-text('SELECT CAB'), a:has-text('SELECT CAB'), button:has-text('BOOK NOW')").first
                try:
                    if await sel_loc.is_visible(timeout=2500):
                        pages_before = len(context.pages)
                        await sel_loc.scroll_into_view_if_needed()
                        await sel_loc.click(force=True)
                        active_page = await _switch_if_new_tab(context, active_page, pages_before)
                except Exception:
                    pass
            await asyncio.sleep(2.5)

        # ---------------- BUSES ----------------
        elif vertical == "buses":
            target_op = (opt.get("operator_name") or opt.get("title") or "").strip().lower()
            dep_time = (opt.get("departure_time") or "").strip()
            selected_matched = await active_page.evaluate(
                """({op, dep}) => {
                    const btns = Array.from(document.querySelectorAll('button, a, span'))
                        .filter(el => /select\\s*seats/i.test((el.innerText || '').trim()));
                    let chosen = null;
                    for (const btn of btns) {
                        let card = btn;
                        for (let i = 0; i < 6 && card.parentElement; i++) card = card.parentElement;
                        const txt = (card.innerText || '').toLowerCase();
                        if ((op && txt.includes(op.slice(0, 18))) || (dep && txt.includes(dep.toLowerCase()))) {
                            chosen = btn;
                            break;
                        }
                    }
                    const target = chosen || btns[0];
                    if (!target) return false;
                    target.scrollIntoView({ block: 'center' });
                    target.click();
                    return !!chosen;
                }""",
                {"op": target_op, "dep": dep_time},
            )
            await asyncio.sleep(2.5)

            await active_page.evaluate(
                """(avoidUpper) => {
                    const seats = Array.from(document.querySelectorAll('[class*="seat"], [class*="Seat"], span[data-testid*="seat"]'));
                    const isAvailable = el => {
                        const cls = (el.className || '').toString().toLowerCase();
                        if (cls.includes('booked') || cls.includes('disabled') || cls.includes('sold') || cls.includes('legend')) return false;
                        const r = el.getBoundingClientRect();
                        return r.width >= 16 && r.width <= 75 && r.height >= 16 && r.height <= 95;
                    };
                    const isUpper = el => {
                        let node = el;
                        for (let i = 0; i < 5 && node; i++) {
                            const tag = ((node.getAttribute?.('data-deck') || '') + ' ' + (node.className || '') + ' ' + (node.id || '')).toLowerCase();
                            if (tag.includes('upper')) return true;
                            node = node.parentElement;
                        }
                        return false;
                    };
                    const valid = seats.filter(isAvailable);
                    const pick = (avoidUpper ? valid.find(s => !isUpper(s)) : null) || valid[0];
                    if (!pick) return false;
                    pick.scrollIntoView({ block: 'center' });
                    pick.click();
                    return true;
                }""",
                avoid_upper,
            )
            await asyncio.sleep(1.5)
            cont = active_page.locator("button:has-text('CONTINUE'), button:has-text('Continue')").last
            try:
                if await cont.is_visible(timeout=2000):
                    await cont.click(force=True)
                    await asyncio.sleep(3.5)
            except Exception:
                pass

        # ---------------- FLIGHTS ----------------
        elif vertical == "flights":
            pages_before = len(context.pages)
            target_air = (opt.get("airline_and_flight") or opt.get("title") or "").strip().lower()
            dep_time = (opt.get("departure_time") or "").strip()
            selected_matched = await active_page.evaluate(
                """({air, dep}) => {
                    const btns = Array.from(document.querySelectorAll('button, a'))
                        .filter(el => /(?:view\\s*prices|book\\s*now|select)/i.test((el.innerText || '').trim()));
                    let chosen = null;
                    const firstTok = (air || '').split(/[^a-z0-9]+/).find(w => w.length >= 3) || '';
                    for (const btn of btns) {
                        let card = btn;
                        for (let i = 0; i < 6 && card.parentElement; i++) card = card.parentElement;
                        const txt = (card.innerText || '').toLowerCase();
                        if ((firstTok && txt.includes(firstTok)) && (!dep || txt.includes(dep.toLowerCase()))) {
                            chosen = btn;
                            break;
                        }
                    }
                    const target = chosen || btns[0];
                    if (!target) return false;
                    target.scrollIntoView({ block: 'center' });
                    target.click();
                    return !!chosen;
                }""",
                {"air": target_air, "dep": dep_time},
            )
            await asyncio.sleep(2.5)
            for btn_sel in ("button:has-text('BOOK NOW')", "button:has-text('Book Now')", "button:has-text('CONTINUE')"):
                btn = active_page.locator(btn_sel).first
                try:
                    if await btn.is_visible(timeout=1800):
                        await btn.click(force=True)
                        active_page = await _switch_if_new_tab(context, active_page, pages_before)
                        break
                except Exception:
                    continue

        # ---------------- TRAINS (Smallest card + smallest class tile!) ----------------
        elif vertical == "trains":
            tnum = re.sub(r"\D", "", str(opt.get("train_number") or ""))
            tname_raw = (opt.get("train_name") or opt.get("title") or "").lower()
            tname_tokens = [
                w for w in re.split(r"[^a-z0-9]+", tname_raw)
                if w in ("shatabdi", "vande", "bharat", "rajdhani", "duronto", "jan", "garib", "sampark", "malwa", "jhelum", "paschim", "dakshin", "sachkhand", "kalka")
            ][:2]
            pref_cls = str(prefs.get("preferred_class") or opt.get("selected_class") or "").upper()

            pages_before = len(context.pages)
            clicked_train = await active_page.evaluate(
                r"""({tnum, nameTokens, prefCls, maxPrice}) => {
                    // Find smallest card containing train metadata + ₹ + class code
                    const clsRe = /\b(?:SL|3A|2A|1A|3E|CC|EC|2S)\b/;
                    const allCards = Array.from(document.querySelectorAll('div, section, li, article'))
                        .filter(el => {
                            const txt = el.innerText || '';
                            if (txt.length < 40 || txt.length > 1400) return false;
                            return txt.includes('₹') && clsRe.test(txt) && /(?:Available|WL|RAC|Waitlist|Updated)/i.test(txt);
                        })
                        .sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);

                    let matchCard = null;
                    if (tnum) {
                        matchCard = allCards.find(el => (el.innerText || '').includes(tnum));
                    }
                    if (!matchCard && nameTokens.length) {
                        matchCard = allCards.find(el => {
                            const low = (el.innerText || '').toLowerCase();
                            return nameTokens.every(tok => low.includes(tok));
                        });
                    }
                    const card = matchCard || allCards[0];
                    if (!card) return { ok: false, matched: false };
                    card.scrollIntoView({ block: 'center' });

                    // Pick the SMALLEST clickable class tile inside that card (e.g. 'CC ₹ 1750 Available 582')
                    const tiles = Array.from(card.querySelectorAll('div, button, a'))
                        .filter(el => {
                            const r = el.getBoundingClientRect();
                            if (r.width < 60 || r.height < 40) return false;
                            const t = (el.innerText || '').trim();
                            return /₹\s*[0-9,]+/.test(t) && clsRe.test(t) && t.length >= 8 && t.length <= 140;
                        })
                        .sort((a, b) => (a.innerText || '').length - (b.innerText || '').length);

                    const availTiles = tiles.filter(el => !/(?:regret|not\s*available|departed)/i.test(el.innerText || ''));
                    const budgetTiles = availTiles.filter(el => {
                        if (!maxPrice) return true;
                        const m = (el.innerText || '').match(/₹\s*([0-9,]+)/);
                        return !m || parseInt(m[1].replace(/,/g, ''), 10) <= maxPrice;
                    });
                    const pool = budgetTiles.length ? budgetTiles : (availTiles.length ? availTiles : tiles);
                    const clsTile = (prefCls && pool.find(el => new RegExp(`\\b${prefCls}\\b`, 'i').test(el.innerText || '')))
                        || pool.find(el => /available/i.test(el.innerText || ''))
                        || pool[0];
                    if (!clsTile) return { ok: false, matched: false };
                    clsTile.click();
                    return { ok: true, matched: !!matchCard, tileText: (clsTile.innerText || '').slice(0, 50) };
                }""",
                {"tnum": tnum, "nameTokens": tname_tokens, "prefCls": pref_cls, "maxPrice": max_price},
            )
            selected_matched = bool(clicked_train.get("matched"))
            active_page = await _switch_if_new_tab(context, active_page, pages_before)
            await asyncio.sleep(2.5)

            # Click follow-up modal/button (e.g. 'Book Now', 'Continue', 'OK, Go Ahead')
            for cont_sel in (
                "button:has-text('Book Now')",
                "a:has-text('Book Now')",
                "button:has-text('BOOK NOW')",
                "button:has-text('Continue')",
                "button:has-text('CONTINUE')",
                "button:has-text('OK, GO AHEAD')",
                "button:has-text('Go Ahead')",
                "button:has-text('Proceed')",
            ):
                btn = active_page.locator(cont_sel).first
                try:
                    if await btn.is_visible(timeout=1500):
                        txt_b = (await btn.inner_text()).strip().lower()
                        if "pay" in txt_b:
                            break
                        pages_before = len(context.pages)
                        await btn.click(force=True)
                        active_page = await _switch_if_new_tab(context, active_page, pages_before)
                        await asyncio.sleep(2.0)
                except Exception:
                    continue

    except Exception as e:
        print(f"[mmt_select_option:{vertical}] Step note: {e}")

    await mmt_dismiss_popups(active_page)
    fill_res = await mmt_autofill_vault_details(active_page, profile, prefs, vertical=vertical)
    pay_info = await mmt_detect_pay_button(active_page, highlight=True)

    return {
        "page": active_page,
        "url": active_page.url,
        "selected_matched": selected_matched,
        "vault_filled": bool(fill_res.get("filled_any")),
        "irctc_id_required": bool(fill_res.get("irctc_id_required")),
        "stuck_on_homepage": mmt_is_still_on_homepage(active_page.url),
        "still_on_listing": mmt_is_listing_page(active_page.url),
        **pay_info,
    }


async def mmt_book_single_vertical(
    page: Page,
    vertical: str,
    from_city: str,
    to_city: str,
    travel_iso: str,
    profile: dict,
    checkout_iso: str = "",
    selected_option: dict | None = None,
    preferences: dict | None = None,
    adults: int = 1,
    rooms: int = 1,
    cab_package: str = "8 Hour-80 Kms",
) -> dict:
    """Standalone MakeMyTrip end-to-end flow: Search -> Date Guard -> Select -> Vault Fill -> Hard-Stop at Pay."""
    v = vertical.lower().strip()
    prefs = preferences or {}

    if v in ("train", "trains", "railways"):
        key = "trains"
        ver = await mmt_train_search(page, from_city, to_city, travel_iso, travel_class=prefs.get("preferred_class", "ALL"))
    elif v in ("hotel", "hotels"):
        key = "hotels"
        ver = await mmt_hotel_search(page, to_city or from_city, travel_iso, checkout_iso or travel_iso, rooms=rooms, adults=adults)
    elif v in ("bus", "buses"):
        key = "buses"
        ver = await mmt_bus_search(page, from_city, to_city, travel_iso)
    elif v in ("cab", "cabs"):
        key = "cabs"
        ttype = "hourly" if (not to_city or from_city.lower() == to_city.lower()) else "outstation_one_way"
        ver = await mmt_cab_search(page, from_city, to_city, travel_iso, trip_type=ttype, cab_package=cab_package)
    else:
        key = "flights"
        ver = await mmt_flight_search(page, from_city, to_city, travel_iso, adults=adults)

    res = await mmt_select_option_and_fill_vault(
        page, key, profile, selected_option=selected_option, preferences=prefs
    )
    return {
        **res,
        "date_verified": bool(ver.get("date_verified")),
        "actual_date_label": ver.get("actual_date_label", ""),
    }