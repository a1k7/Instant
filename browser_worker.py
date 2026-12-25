import os
import json
import re
import socket
import asyncio
from datetime import datetime
from urllib.parse import quote, quote_plus, parse_qs, urlparse
import sys

import sentinel_guard
from playwright.async_api import async_playwright
from google import genai
from google.genai import types, errors
from pydantic import BaseModel
from dotenv import load_dotenv
import vault_db
from mmt_exact import (
    mmt_flight_search,
    mmt_hotel_search,
    mmt_bus_search,
    mmt_cab_search,
    mmt_train_search,
    mmt_select_option_and_fill_vault,
    mmt_is_still_on_homepage,
    mmt_is_listing_page,
    mmt_detect_pay_button,
    mmt_autofill_vault_details,
)
from makemytrip_engine import dismiss_mmt_popups, scrape_mmt_live_options

load_dotenv()
# Backward-compatible alias for older code calling the previous name
mmt_select_best_and_fill_vault = mmt_select_option_and_fill_vault
ai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

VISION_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-2.0-flash",
]

APP_URLS = {
    "zepto": "https://www.zeptonow.com",
    "blinkit": "https://blinkit.com",
    "instamart": "https://www.swiggy.com/instamart",
    "irctc": "https://www.irctc.co.in/nget/train-search",
    "bookmyshow": "https://in.bookmyshow.com",
    "makemytrip": "https://www.makemytrip.com",
    "redbus": "https://www.redbus.in",
    "airbnb": "https://www.airbnb.co.in",
    "agoda": "https://www.agoda.com",
    "goibibo": "https://www.goibibo.com",
    "amazon": "https://www.amazon.in",
    "flipkart": "https://www.flipkart.com",
    "swiggy": "https://www.swiggy.com",
    "zomato": "https://www.zomato.com",
}


def _find_free_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(("127.0.0.1", preferred)) != 0:
            return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _build_selected_option(vertical: str, target_title: str, selected_option: dict | None) -> dict:
    """Guarantees mmt_select_option_and_fill_vault receives rich matching metadata."""
    opt = dict(selected_option or {})
    title = (target_title or opt.get("title") or "").strip()
    if title and "title" not in opt:
        opt["title"] = title

    if vertical == "hotels" and not opt.get("hotel_name") and title:
        opt["hotel_name"] = title
    elif vertical == "cabs" and not opt.get("provider_and_car") and title:
        opt["provider_and_car"] = title
    elif vertical == "flights" and not opt.get("airline_and_flight") and title:
        opt["airline_and_flight"] = title
    elif vertical == "buses" and not opt.get("operator_name") and title:
        opt["operator_name"] = title
    elif vertical == "trains":
        if not opt.get("train_number") and title:
            m_num = re.search(r"\b(\d{5})\b", title)
            if m_num:
                opt["train_number"] = m_num.group(1)
        if not opt.get("train_name") and title:
            opt["train_name"] = title
    return opt


class ProductChoice(BaseModel):
    card_index: int
    clicks: int
    matched_title: str
    price_inr: float


class ScreenAction(BaseModel):
    action: str
    target_text: str
    reason: str


class UniversalStep(BaseModel):
    action: str          # "click", "type", "select_option", "press_enter", "scroll", "done", "otp_required", "captcha_required"
    element_id: int
    x: int
    y: int
    text_to_type: str
    reason: str


class StoreQuote(BaseModel):
    eta_minutes: int
    total_inr: float
    summary: str


class AuthCheckResult(BaseModel):
    is_logged_in: bool
    reason: str


class OtpCheckResult(BaseModel):
    otp_required: bool


def _sync_generate_with_fallback(contents, config):
    last_err = None
    for model_name in VISION_MODELS:
        try:
            return ai_client.models.generate_content(
                model=model_name,
                contents=contents,
                config=config,
            )
        except errors.ServerError as e:
            last_err = e
            import time
            time.sleep(1.0)
        except errors.ClientError as e:
            last_err = e
            code = getattr(e, "code", None)
            if code in (404, 429):
                import time
                time.sleep(0.5)
                continue
            raise
    raise last_err


async def _vision_generate_with_fallback(contents, config):
    last_err = None
    for model_name in VISION_MODELS:
        try:
            return ai_client.models.generate_content(
                model=model_name,
                contents=contents,
                config=config,
            )
        except errors.ServerError as e:
            last_err = e
            await asyncio.sleep(1.0)
        except errors.ClientError as e:
            last_err = e
            code = getattr(e, "code", None)
            if code in (404, 429):
                await asyncio.sleep(0.5)
                continue
            raise
    raise last_err


def _extract_payable_total(page_text: str) -> float:
    cleaned = re.sub(r"(?:you\s+)?saved\s*₹\s*[0-9]+(?:\.[0-9]{1,2})?", "", page_text, flags=re.I)
    m_primary = re.search(
        r"(?:Grand\s*total|To\s*Pay|Click\s*to\s*Pay|Total\s*Payable|Amount\s*Payable|Subtotal\s*\([^)]+\)|Order\s*Total)\s*[:\-]?\s*₹\s*([0-9,]+(?:\.[0-9]{1,2})?)",
        cleaned,
        re.I,
    )
    if m_primary:
        return float(m_primary.group(1).replace(",", ""))
    m_bottom_bar = re.search(
        r"₹\s*([0-9,]+(?:\.[0-9]{1,2})?)\s+TOTAL\b",
        cleaned,
        re.I,
    )
    if m_bottom_bar:
        return float(m_bottom_bar.group(1).replace(",", ""))
    return 0.0


def _ai_pick_product(requested_name: str, requested_qty: str, candidates: list[dict]) -> ProductChoice:
    prompt = (
        f"User wants: '{requested_name}' with quantity '{requested_qty}'.\n"
        f"Available store cards:\n{json.dumps(candidates, indent=2)}\n\n"
        "Pick the 0-based `card_index` that genuinely matches the requested item. "
        "Calculate `clicks` needed for requested qty. Extract unit `price_inr` (0 if unreadable). Set card_index=-1 if no match."
    )
    try:
        resp = _sync_generate_with_fallback(
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ProductChoice,
            ),
        )
        return ProductChoice(**json.loads(resp.text))
    except Exception:
        return ProductChoice(card_index=0 if candidates else -1, clicks=1, matched_title=requested_name, price_inr=0)


def _ai_analyze_checkout_screen(screenshot_bytes: bytes, clickable_texts: list[str], goal: str) -> ScreenAction:
    prompt = (
        f"Goal: {goal}\n"
        f"Visible clickable elements: {json.dumps(clickable_texts[:45])}\n\n"
        "Inspect this live screenshot.\n"
        "- If a scannable UPI QR code is ALREADY clearly visible on screen, set action='qr_visible'.\n"
        "- Otherwise, pick the single best visible button/tab text to advance toward payment, set action='click_text', and put that exact label in target_text."
    )
    try:
        resp = _sync_generate_with_fallback(
            contents=[
                types.Part.from_bytes(data=screenshot_bytes, mime_type="image/png"),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=ScreenAction,
            ),
        )
        return ScreenAction(**json.loads(resp.text))
    except Exception:
        return ScreenAction(action="done", target_text="", reason="Fallback stop")


async def _ai_plan_universal_step(screenshot_bytes: bytes, elements: list[dict], goal: str) -> UniversalStep:
    prompt = (
        f"Goal: {goal}\n"
        f"Interactive elements on screen (1280x850 viewport):\n{json.dumps(elements[:70], indent=2)}\n\n"
        "LIVE SITE RULES (FOLLOW STRICTLY):\n"
        "1. HARD STOP AT PAYMENT: NEVER click 'PAY NOW', 'PROCEED TO PAY', 'PAY & BOOK', 'PAY ₹...', 'MAKE PAYMENT', or 'COMPLETE PAYMENT'. Once on a review/booking page where a Pay button is visible, STOP IMMEDIATELY with action='done'.\n"
        "2. OTP / VERIFICATION / IRCTC SCREEN: If you see 'Verify email address', 'Enter OTP', 'One Time Password', or 'IRCTC User ID' required to proceed — STOP IMMEDIATELY with action='otp_required'. NEVER invent fake codes or usernames.\n"
        "3. MAKEMYTRIP HOTELS LISTING: Do NOT stop on hotel search results! Click directly on the EXACT hotel name/title text (never the heart icon or photo carousel arrow). On the hotel details page, click 'BOOK THIS NOW' or 'SELECT ROOM' to reach the review/checkout page.\n"
        "4. MAKEMYTRIP CABS LISTING: Do NOT stop on cab search results! Click the blue 'SELECT CAB' button on the matching vehicle card (or first suitable option) to reach the Cabs Review page.\n"
        "5. MAKEMYTRIP TRAINS LISTING: Do NOT stop on train search results! Click directly inside the class availability tile (e.g., 'CC ₹1750 Available', '3A ₹... Available') on the target train card, then click 'Book Now' / 'Continue' / 'Add Traveller' to reach the booking review page.\n"
        "6. MAKEMYTRIP FLIGHTS LISTING: Click 'VIEW PRICES' then 'BOOK NOW' on the base fare to reach the flight review page.\n"
        "7. MAKEMYTRIP AUTOCOMPLETE & POPUPS: Whenever typing a city, immediately click the first matching city row. If 'Rooms & Guests' is open, click 'APPLY' first, then 'SEARCH'.\n"
        "8. CAPTCHA: If you see a CAPTCHA image, set action='captcha_required'.\n"
        "9. NO LOOPS: Do NOT repeat the same click if the page didn't change — try a different element or scroll down."
    )
    try:
        resp = await _vision_generate_with_fallback(
            contents=[
                types.Part.from_bytes(data=screenshot_bytes, mime_type="image/png"),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=UniversalStep,
            ),
        )
        return UniversalStep(**json.loads(resp.text))
    except Exception:
        return UniversalStep(action="done", element_id=-1, x=0, y=0, text_to_type="", reason="Planner fallback")


def _ai_read_store_quote(screenshot_bytes: bytes, store_name: str) -> StoreQuote:
    prompt = (
        f"Read the delivery ETA in minutes and final Grand Total / To Pay price (in INR, NOT savings) from this {store_name} cart screenshot. "
        "If ETA is not shown, estimate 12. Provide a short 1-line summary."
    )
    try:
        resp = _sync_generate_with_fallback(
            contents=[
                types.Part.from_bytes(data=screenshot_bytes, mime_type="image/png"),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=StoreQuote,
            ),
        )
        return StoreQuote(**json.loads(resp.text))
    except Exception:
        return StoreQuote(eta_minutes=15, total_inr=0.0, summary="Cart populated")


class UserBrowserSession:
    def __init__(self, user_id: int, profile_dir: str | None = None, cdp_port: int | None = None):
        self.user_id = int(user_id)
        self.profile_dir = profile_dir or os.path.abspath(f"./profiles/user_{self.user_id}")
        os.makedirs(self.profile_dir, exist_ok=True)
        self.cdp_port = cdp_port or _find_free_port(9222 + (self.user_id % 400))
        self.pw = None
        self.context = None
        self.page = None
        self._start_lock = asyncio.Lock()

    async def search_mmt_realtime(
        self,
        vertical: str,
        origin: str = "",
        destination: str = "",
        travel_date: str = "",
        sort_by: str = "best_value",
        limit: int = 4,
    ) -> dict:
        await self.start()
        return await scrape_mmt_live_options(
            page=self.page,
            vertical=vertical,
            origin=origin,
            destination=destination,
            travel_date=travel_date,
            sort_by=sort_by,
            limit=limit,
        )

    async def start(self):
        async with self._start_lock:
            if self.page and not self.page.is_closed():
                vault_db.save_browser_cdp(self.user_id, f"http://127.0.0.1:{self.cdp_port}")
                return
            await self.close()
            self.pw = await async_playwright().start()
            self.context = await self.pw.chromium.launch_persistent_context(
                user_data_dir=self.profile_dir,
                channel="chrome",
                headless=False,
                viewport={"width": 1280, "height": 850},
                permissions=["geolocation"],
                geolocation={"latitude": 23.0775, "longitude": 76.8513},
                args=[
                    f"--remote-debugging-port={self.cdp_port}",
                    "--disable-blink-features=AutomationControlled",
                ],
            )
            self.page = self.context.pages[0] if self.context.pages else await self.context.new_page()
            vault_db.save_browser_cdp(self.user_id, f"http://127.0.0.1:{self.cdp_port}")

    async def _wait_for_page_ready(self, page=None):
        p = page or self.page
        try:
            await p.wait_for_load_state("networkidle", timeout=2500)
        except Exception:
            pass
        await asyncio.sleep(1.0)

    async def _collect_interactive_elements(self, page=None) -> list[dict]:
        p = page or self.page
        raw = await p.evaluate("""() => {
            const nodes = Array.from(document.querySelectorAll('a, button, input, select, textarea, [role="button"], [role="option"], [data-cy], li'));
            const out = [];
            for (const el of nodes) {
                const rect = el.getBoundingClientRect();
                if (rect.width < 8 || rect.height < 8) continue;
                if (rect.bottom < 0 || rect.top > window.innerHeight || rect.right < 0 || rect.left > window.innerWidth) continue;
                const style = window.getComputedStyle(el);
                if (style.visibility === 'hidden' || style.display === 'none' || parseFloat(style.opacity) === 0) continue;
                const text = (el.innerText || el.value || el.getAttribute('placeholder') || el.getAttribute('aria-label') || el.getAttribute('data-cy') || '').trim().replace(/\\s+/g, ' ');
                if (!text && el.tagName !== 'INPUT') continue;
                out.push({
                    id: out.length,
                    tag: el.tagName.toLowerCase(),
                    type: el.getAttribute('type') || '',
                    text: text.slice(0, 70),
                    x: Math.round(rect.left + rect.width / 2),
                    y: Math.round(rect.top + rect.height / 2)
                });
                if (out.length >= 70) break;
            }
            return out;
        }""")
        return raw or []

    async def run_mmt_end_to_end_segment(
        self,
        vertical: str,
        origin: str,
        destination: str,
        start_iso: str,
        end_iso: str = "",
        adults: int = 1,
        rooms: int = 1,
        profile: dict | None = None,
        tag: str = "seg",
        cab_trip_type: str = "outstation_one_way",
        target_title: str = "",
        selected_option: dict | None = None,
        preferences: dict | None = None,
        pickup_address: str = "",
        cab_package: str = "8 Hour-80 Kms",
        segment_role: str = "",
    ) -> dict:
        """
        Hybrid End-to-End MakeMyTrip Segment Runner:
          1. ALWAYS opens a fresh dedicated tab (so outbound & return trains NEVER collide!).
          2. Runs deterministic search (+ direct URL fallback for trains!).
          3. Clicks exact Hotel name / SELECT CAB / Train class tile / Flight fare.
          4. If STILL on homepage OR stuck on listing page, triggers Gemini Vision self-heal
             to click into the property/cab/train booking page (NEVER sends Vault PII to LLM!).
          5. Runs local Vault autofill (name, age, gender, berth, pickup address, email, phone).
          6. Verifies Pay button visibility via `mmt_detect_pay_button()`, scrolls & highlights it,
             and HARD-STOPS so the user only clicks Pay.
        """
        await self.start()
        tab = await self.context.new_page()
        await tab.bring_to_front()
        v = vertical.lower().strip()
        if v in ("train", "railway", "railways"):
            v = "trains"
        elif v in ("hotel", "stay"):
            v = "hotels"
        elif v in ("cab", "taxi", "car"):
            v = "cabs"
        elif v in ("flight", "air"):
            v = "flights"
        elif v in ("bus",):
            v = "buses"

        prefs = dict(preferences or {})
        if pickup_address and not prefs.get("pickup_address"):
            prefs["pickup_address"] = pickup_address
        if destination and not prefs.get("default_city"):
            prefs["default_city"] = destination

        opt = _build_selected_option(v, target_title, selected_option)

        try:
            # 1. Deterministic Search (with direct URL fallback for trains)
            if v == "hotels":
                search_dest = (
                    f"{opt.get('hotel_name')}, {destination}".strip(", ")
                    if opt.get("hotel_name") and opt["hotel_name"].lower() not in destination.lower()
                    else destination
                )
                await mmt_hotel_search(
                    tab,
                    city_or_hotel=search_dest,
                    checkin_iso=start_iso,
                    checkout_iso=end_iso or start_iso,
                    rooms=rooms,
                    adults=adults,
                )
            elif v == "buses":
                await mmt_bus_search(tab, from_city=origin, to_city=destination, travel_iso=start_iso)
            elif v == "trains":
                await mmt_train_search(
                    tab,
                    from_city=origin,
                    to_city=destination,
                    travel_iso=start_iso,
                    travel_class=prefs.get("preferred_class", "ALL"),
                    quota=prefs.get("quota", ""),
                )
            elif v == "flights":
                await mmt_flight_search(
                    tab,
                    from_city=origin,
                    to_city=destination,
                    departure_iso=start_iso,
                    adults=adults,
                    travel_class=prefs.get("flight_class", ""),
                )
            elif v == "cabs":
                eff_trip = "hourly" if (not destination or origin.strip().lower() == destination.strip().lower()) else cab_trip_type
                await mmt_cab_search(
                    tab,
                    from_city=origin or destination,
                    to_city=destination,
                    departure_iso=start_iso,
                    trip_type=eff_trip,
                    cab_package=cab_package,
                )
            else:
                await mmt_train_search(tab, from_city=origin, to_city=destination, travel_iso=start_iso)

            # 2. If still stuck on homepage, let Vision finish search
            if mmt_is_still_on_homepage(tab.url):
                print(f"[{tag}] Stuck on homepage — activating Vision search self-heal...")
                vision_search_goal = (
                    f"Complete this MakeMyTrip {v} search for {segment_role or v}: "
                    f"From='{origin}', To/City='{destination}', Date='{start_iso}'"
                    f"{f', Check-out={end_iso}' if end_iso else ''}, Adults={adults}. "
                    f"Pick the autosuggest matches, set date, click APPLY if needed, click SEARCH, "
                    f"then open '{target_title or 'the best matching option'}' and STOP as soon as a Pay button appears. NEVER click Pay."
                )
                await self.run_vision_agent_on_page(
                    tab, "", vision_search_goal, max_steps=10, keep_other_tabs=True, profile=profile, tag=f"{tag}_home_heal"
                )

            # 3. Deterministic option selection (hotel title / SELECT CAB / train class tile / flight fare) + local Vault fill
            res = await mmt_select_option_and_fill_vault(
                tab, v, profile or {}, selected_option=opt, preferences=prefs
            )
            final_page = res["page"]

            # 4. CRITICAL FIX: Also self-heal if STILL stuck on listing page (not just homepage!)
            if (mmt_is_listing_page(final_page.url) or not res.get("ready_for_payment")) and not res.get("irctc_id_required"):
                print(f"[{tag}] Did not reach Pay screen deterministically (url={final_page.url}) — activating Vision click-through self-heal...")
                click_hint = {
                    "hotels": f"Click directly on the hotel name '{opt.get('hotel_name') or target_title or 'top match'}', then on the property page click 'BOOK THIS NOW' or 'SELECT ROOM' to reach the review/checkout page.",
                    "cabs": f"Click the blue 'SELECT CAB' button for '{opt.get('provider_and_car') or target_title or 'best sedan/hatchback'}' to open the Cabs Review page.",
                    "trains": f"Click an available class tile (e.g., CC / 3A / SL with ₹ and Available) on train '{opt.get('train_name') or target_title or 'first available train'}', then click 'Book Now' / 'Continue'. If IRCTC User ID is required, stop with otp_required.",
                    "flights": f"Click 'VIEW PRICES' then 'BOOK NOW' on '{opt.get('airline_and_flight') or target_title or 'first flight'}' to open the review page.",
                    "buses": "Click 'Select Seats', pick an available seat, and click 'CONTINUE'.",
                }.get(v, "Select the best matching option and continue to the review page.")

                vision_res = await self.run_vision_agent_on_page(
                    final_page,
                    "",
                    f"{click_hint} HARD STOP before Pay — NEVER click any Pay / Proceed to Pay button.",
                    max_steps=8,
                    keep_other_tabs=True,
                    profile=profile,
                    tag=f"{tag}_click_heal",
                )
                # Ensure Vault details are injected locally after Vision advances to review page
                final_page = self.context.pages[-1] if (vision_res.get("url") and self.context.pages) else final_page
                for p in reversed(self.context.pages):
                    if not p.is_closed() and p.url == vision_res.get("url"):
                        final_page = p
                        break
                fill_res = await mmt_autofill_vault_details(final_page, profile or {}, prefs, vertical=v)
                pay_info = await mmt_detect_pay_button(final_page, highlight=True)
                res.update({
                    "page": final_page,
                    "url": final_page.url,
                    "vault_filled": res.get("vault_filled") or bool(fill_res.get("filled_any")),
                    "irctc_id_required": res.get("irctc_id_required") or bool(fill_res.get("irctc_id_required")),
                    "vision_status": vision_res.get("status", ""),
                    **pay_info,
                })

            tab_idx = self.context.pages.index(final_page) if final_page in self.context.pages else len(self.context.pages) - 1
            shot_path = f"mmt_e2e_{self.user_id}_{tag}.png"
            try:
                await final_page.screenshot(path=shot_path, full_page=False)
            except Exception:
                shot_path = ""

            still_home = mmt_is_still_on_homepage(final_page.url)
            still_listing = mmt_is_listing_page(final_page.url)
            if still_home:
                status = "STUCK_HOMEPAGE"
                note = f"Opened MakeMyTrip {v} homepage (manual search needed)."
            elif res.get("irctc_id_required"):
                status = "IRCTC_ID_REQUIRED"
                note = f"Reached {v} booking page — enter your IRCTC User ID to reveal Pay."
            elif res.get("ready_for_payment"):
                status = "PAY_READY"
                pay_lbl = res.get("pay_button_label") or "Pay"
                note = f"Details filled & hard-stopped at '{pay_lbl}' — only tap Pay!"
            elif not still_listing:
                status = "REVIEW_REACHED"
                note = f"Opened {v} review/booking page — check any missing required field & tap Pay."
            else:
                status = "LISTING_ONLY"
                note = f"Loaded {v} search results — tap your preferred option manually to proceed."

            return {
                "status": status,
                "ready_for_payment": bool(res.get("ready_for_payment")),
                "pay_button_label": res.get("pay_button_label", ""),
                "url": final_page.url,
                "tab_idx": tab_idx,
                "screenshot": shot_path,
                "vault_filled": bool(res.get("vault_filled")),
                "selected_matched": bool(res.get("selected_matched")),
                "segment_role": segment_role or tag,
                "vertical": v,
                "note": note,
            }
        except Exception as e:
            shot_path = f"mmt_e2e_{self.user_id}_{tag}.png"
            try:
                await tab.screenshot(path=shot_path, full_page=False)
            except Exception:
                shot_path = ""
            tab_idx = self.context.pages.index(tab) if tab in self.context.pages else len(self.context.pages) - 1
            return {
                "status": "ERROR",
                "ready_for_payment": False,
                "url": tab.url,
                "tab_idx": tab_idx,
                "screenshot": shot_path,
                "vault_filled": False,
                "segment_role": segment_role or tag,
                "vertical": v,
                "note": f"Error ({str(e)[:120]})",
            }

    async def run_mmt_trip_segments(
        self,
        segments: list[dict],
        profile: dict | None = None,
        preferences: dict | None = None,
    ) -> list[dict]:
        """
        Sequential orchestrator for all 4 trip segments (supports mixed modes,
        e.g. Outbound Flight -> Hotel -> Local Cab -> Return Train!).
        Each segment opens its own dedicated tab so return train ALWAYS opens cleanly.
        """
        results = []
        for idx, seg in enumerate(segments, start=1):
            role = seg.get("segment_role") or seg.get("tag") or f"seg_{idx}"
            print(f"[trip_orchestrator] ({idx}/{len(segments)}) Running {role} ({seg.get('vertical')})...")
            res = await self.run_mmt_end_to_end_segment(
                vertical=seg.get("vertical", "trains"),
                origin=seg.get("origin", ""),
                destination=seg.get("destination", ""),
                start_iso=seg.get("start_iso", ""),
                end_iso=seg.get("end_iso", ""),
                adults=int(seg.get("adults", 1)),
                rooms=int(seg.get("rooms", 1)),
                profile=profile,
                tag=f"{idx}_{role}",
                cab_trip_type=seg.get("cab_trip_type", "hourly"),
                target_title=seg.get("target_title", ""),
                selected_option=seg.get("selected_option"),
                preferences=seg.get("preferences") or preferences,
                pickup_address=seg.get("pickup_address", ""),
                cab_package=seg.get("cab_package", "8 Hour-80 Kms"),
                segment_role=role,
            )
            res["title"] = seg.get("target_title") or seg.get("destination") or role
            results.append(res)
            await asyncio.sleep(0.8)
        return results

    async def _auto_select_bus_seat_and_continue(self, page) -> bool:
        try:
            url = (page.url or "").lower()
            if "bus-tickets/search" not in url and "bus" not in url:
                return False
            body = await page.inner_text("body")
            if "no seats selected" not in body.lower() and "select pickup" not in body.lower():
                sel_btn = page.locator(
                    "button:has-text('Select Seats'), a:has-text('Select Seats'), span:has-text('Select Seats'), div:has-text('SELECT SEATS')"
                ).first
                if await sel_btn.is_visible():
                    await sel_btn.click(force=True)
                    await asyncio.sleep(2.0)

            clicked_seat = await page.evaluate("""() => {
                const candidates = Array.from(document.querySelectorAll('[class*="seat"], [class*="Seat"], span[data-testid*="seat"], div[data-testid*="seat"], li[class*="seat"]'));
                for (const el of candidates) {
                    const cls = (el.className || '').toString().toLowerCase();
                    if (cls.includes('booked') || cls.includes('disabled') || cls.includes('sold') || cls.includes('unavailable') || cls.includes('header') || cls.includes('legend')) continue;
                    const rect = el.getBoundingClientRect();
                    if (rect.width >= 16 && rect.width <= 70 && rect.height >= 16 && rect.height <= 90) {
                        el.scrollIntoView({block: 'center'});
                        el.click();
                        return true;
                    }
                }
                return false;
            }""")
            if clicked_seat:
                await asyncio.sleep(1.5)

            cont_btn = page.locator("button:has-text('CONTINUE'), button:has-text('Continue'), span:has-text('CONTINUE')").last
            if await cont_btn.is_visible():
                await cont_btn.click(force=True)
                await asyncio.sleep(3.5)
                return True
        except Exception as e:
            print(f"[mmt_bus_seat] Auto-select note: {e}")
        return False

    async def _autofill_mmt_traveller_details(self, page, profile: dict) -> bool:
        """Delegates to mmt_exact.mmt_autofill_vault_details (local-only, never leaks PII to LLM)."""
        if not profile:
            return False
        u = (page.url or "").lower()
        vertical = (
            "hotels" if "hotel" in u else
            "cabs" if "cab" in u else
            "trains" if "rail" in u else
            "flights" if "flight" in u else
            "buses" if "bus" in u else ""
        )
        res = await mmt_autofill_vault_details(page, profile, vertical=vertical)
        return bool(res.get("filled_any"))

    async def get_or_create_domain_tab(self, url: str):
        await self.start()
        domain = urlparse(url).netloc.replace("www.", "").lower()
        if domain:
            for p in self.context.pages:
                if not p.is_closed() and domain in (p.url or "").lower():
                    await p.bring_to_front()
                    return p
        for p in self.context.pages:
            if not p.is_closed() and (p.url or "") in ("about:blank", ""):
                return p
        return await self.context.new_page()

    async def verify_or_login_site(self, site_name: str, entry_url: str, cred: dict | None) -> dict:
        await self.start()
        tab = await self.get_or_create_domain_tab(entry_url)
        await tab.bring_to_front()
        self.page = tab

        target_domain = urlparse(entry_url).netloc.replace("www.", "").lower()
        if not target_domain or target_domain not in (tab.url or "").lower():
            await tab.goto(entry_url, wait_until="domcontentloaded", timeout=25000)
            await self._wait_for_page_ready(tab)

        try:
            for frame in tab.frames:
                if "accounts.google.com/gsi" in (frame.url or ""):
                    btn = frame.locator("button, div[role='button']").first
                    if await btn.is_visible():
                        await btn.click(force=True)
                        await asyncio.sleep(2.5)
                        return {"signed_in": True, "status": "LOGGED_IN", "page": tab}
        except Exception:
            pass

        shot = f"auth_check_{self.user_id}.png"
        await tab.screenshot(path=shot, full_page=False)
        with open(shot, "rb") as f:
            img_bytes = f.read()

        check_prompt = (
            f"Look at this screenshot of '{site_name}'. Is a user ALREADY logged in (shows avatar/initials, 'My Trips', 'Logout', 'Hi <Name>') "
            "or is there a prominent 'Login' / 'Sign in' button/modal? "
            "If no login wall is shown yet, set is_logged_in=true."
        )
        try:
            res = await asyncio.wait_for(
                _vision_generate_with_fallback(
                    contents=[types.Part.from_bytes(data=img_bytes, mime_type="image/png"), check_prompt],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=AuthCheckResult,
                        temperature=0.0,
                    ),
                ),
                timeout=20.0,
            )
            if AuthCheckResult(**json.loads(res.text)).is_logged_in:
                return {"signed_in": True, "status": "LOGGED_IN", "page": tab}
        except asyncio.TimeoutError:
            return {"signed_in": False, "status": "NEED_CREDENTIALS", "page": tab, "screenshot": shot}

        if not cred or not cred.get("identifier"):
            return {"signed_in": False, "status": "NEED_CREDENTIALS", "page": tab, "screenshot": shot}

        secret_map = sentinel_guard.build_secret_map(cred=cred)
        login_goal = (
            f"Sign into '{site_name}' on this page. Click 'Login' or 'Sign in' if needed. "
            "Type '{{VAULT_ID}}' into username/email/phone and '{{VAULT_SECRET}}' into password (if present). "
            "If CAPTCHA appears set action='captcha_required'. If OTP appears set action='otp_required'."
        )
        login_res = await self.run_vision_agent_on_page(
            tab, "", login_goal, max_steps=5, secret_map=secret_map, tag=f"auth_{site_name}"
        )
        if login_res.get("status") in ("CAPTCHA_REQUIRED", "OTP_REQUIRED"):
            return {"signed_in": False, "status": login_res["status"], "page": tab, "screenshot": login_res["screenshot"]}

        post_shot = f"auth_post_{self.user_id}.png"
        await tab.screenshot(path=post_shot, full_page=False)
        with open(post_shot, "rb") as f:
            post_bytes = f.read()

        try:
            otp_res = await asyncio.wait_for(
                _vision_generate_with_fallback(
                    contents=[
                        types.Part.from_bytes(data=post_bytes, mime_type="image/png"),
                        "Does this screen ask for an OTP / verification code / CAPTCHA?",
                    ],
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=OtpCheckResult,
                        temperature=0.0,
                    ),
                ),
                timeout=20.0,
            )
            if OtpCheckResult(**json.loads(otp_res.text)).otp_required:
                return {"signed_in": False, "status": "OTP_REQUIRED", "page": tab, "screenshot": post_shot}
        except asyncio.TimeoutError:
            pass

        return {"signed_in": True, "status": "LOGGED_IN", "page": tab, "screenshot": post_shot}

    async def run_vision_agent_on_page(
        self,
        page,
        url: str,
        goal: str,
        max_steps: int = 18,
        secret_map: dict | None = None,
        allow_high_risk: bool = False,
        tag: str = "tab",
        profile: dict | None = None,
        keep_other_tabs: bool = False,
    ) -> dict:
        if not keep_other_tabs and self.context and len(self.context.pages) > 1:
            for extra_p in list(self.context.pages):
                if extra_p != page and not extra_p.is_closed():
                    try:
                        await extra_p.close()
                    except Exception:
                        pass

        if url:
            if "makemytrip.com/bus/" in url.lower() and "bus-tickets" not in url.lower():
                url = "https://www.makemytrip.com/bus-tickets/"
            await page.goto(url, wait_until="domcontentloaded")
            await self._wait_for_page_ready(page)
            if "makemytrip.com" in url.lower():
                await dismiss_mmt_popups(page)

        last_status = "DONE"
        last_reason = "Completed"
        pending_action = None
        action_history = []
        last_sig = None
        repeat_count = 0

        for step_idx in range(max_steps):
            print(f"[{tag}] Step {step_idx + 1}/{max_steps}: capturing screen...")
            shot_bytes = await page.screenshot(full_page=False)
            try:
                cur_url_l = (page.url or "").lower()
                body_lower = (await page.inner_text("body")).lower()
                if any(k in body_lower for k in ("verify email address", "enter otp", "one time password (otp)", "enter the otp")):
                    last_status = "OTP_REQUIRED"
                    last_reason = "OTP verification screen detected"
                    break

                # Hard-stop check: if Pay button is already visible on a booking/review page, stop immediately!
                if "makemytrip.com" in cur_url_l and not mmt_is_listing_page(cur_url_l):
                    pay_chk = await mmt_detect_pay_button(page, highlight=False)
                    if pay_chk.get("ready_for_payment"):
                        if profile:
                            await self._autofill_mmt_traveller_details(page, profile)
                        await mmt_detect_pay_button(page, highlight=True)
                        last_status = "PAY_READY"
                        last_reason = f"Reached '{pay_chk.get('pay_button_label') or 'Pay'}' — hard-stopped."
                        break

                if "makemytrip.com/bus-tickets/search" in cur_url_l and ("no seats selected" in body_lower or "select seats" in body_lower):
                    if await self._auto_select_bus_seat_and_continue(page):
                        continue

                if profile and ("traveller details" in body_lower or "complete your booking" in body_lower):
                    if await self._autofill_mmt_traveller_details(page, profile):
                        await mmt_detect_pay_button(page, highlight=True)
                        last_status = "DONE"
                        last_reason = "Vault traveler details auto-filled — hard-stopped before Pay."
                        break
            except Exception:
                pass

            elements = await self._collect_interactive_elements(page)
            recent_ctx = "\n".join(f"- {h}" for h in action_history[-5:]) or "None yet."
            goal_with_mem = (
                f"{goal}\n\n"
                f"CURRENT URL: {page.url}\n"
                f"RECENT ACTIONS ALREADY TAKEN (do NOT repeat if unchanged):\n{recent_ctx}"
            )

            try:
                step = await asyncio.wait_for(
                    _ai_plan_universal_step(shot_bytes, elements, goal_with_mem),
                    timeout=20.0,
                )
            except asyncio.TimeoutError:
                continue

            print(f"[{tag}] Action={step.action} | Reason={step.reason}")
            last_reason = step.reason or last_reason
            action_history.append(
                f"Step {step_idx + 1}: {step.action} ('{step.text_to_type or ''}') - {step.reason}"
            )

            if step.action == "done":
                last_status = "DONE"
                break
            if step.action == "otp_required":
                last_status = "OTP_REQUIRED"
                break
            if step.action == "captcha_required":
                last_status = "CAPTCHA_REQUIRED"
                break

            tx, ty = step.x, step.y
            el_text = ""
            if 0 <= step.element_id < len(elements):
                tx = elements[step.element_id]["x"]
                ty = elements[step.element_id]["y"]
                el_text = elements[step.element_id].get("text", "")

            cur_sig = (step.action, el_text.lower(), tx // 10, ty // 10, page.url)
            if cur_sig == last_sig:
                repeat_count += 1
                if repeat_count >= 2:
                    await page.mouse.wheel(0, 500)
                    await asyncio.sleep(1.2)
                    repeat_count = 0
                    continue
            else:
                last_sig = cur_sig
                repeat_count = 0

            # Extra hard-stop guard: NEVER click any Pay CTA via Vision
            if step.action == "click" and re.search(
                r"\b(?:pay\s*now|proceed\s*to\s*pay|pay\s*&\s*book|make\s*payment|complete\s*payment|pay\s*₹)\b",
                el_text or "",
                re.I,
            ):
                print(f"[{tag}] HARD-STOP blocked Vision click on Pay button: '{el_text}'")
                last_status = "PAY_READY"
                last_reason = f"Hard-stopped at '{el_text}'"
                break

            if step.action == "click" and tx > 0 and ty > 0:
                if not allow_high_risk and sentinel_guard.is_high_risk_action(el_text, step.reason):
                    last_status = "APPROVAL_REQUIRED"
                    pending_action = {"x": tx, "y": ty, "text": el_text, "reason": step.reason}
                    break

                pages_before = len(self.context.pages)
                await page.mouse.click(tx, ty)
                await asyncio.sleep(2.5)

                if len(self.context.pages) > pages_before:
                    old_tab = page
                    new_tab = self.context.pages[-1]
                    try:
                        await new_tab.wait_for_load_state("domcontentloaded", timeout=15000)
                    except Exception:
                        pass
                    await new_tab.bring_to_front()
                    page = new_tab
                    self.page = new_tab
                    if not keep_other_tabs:
                        try:
                            if old_tab != new_tab and not old_tab.is_closed():
                                await old_tab.close()
                        except Exception:
                            pass

            elif step.action == "type" and tx > 0 and ty > 0:
                real_text = sentinel_guard.resolve_standin_tokens(step.text_to_type, secret_map)
                if not real_text:
                    last_status = "NEED_CREDENTIALS"
                    break
                await page.mouse.click(tx, ty, click_count=3)
                await asyncio.sleep(0.2)
                await page.keyboard.press("Backspace")
                await page.keyboard.type(real_text, delay=35)
                await asyncio.sleep(0.8)
                if any(k in (el_text + " " + (step.reason or "")).lower() for k in ("search", "query", "find")):
                    await page.keyboard.press("Enter")
                    await asyncio.sleep(2.5)

            elif step.action == "select_option" and step.text_to_type:
                target_val = step.text_to_type.strip().lower()
                await page.evaluate("""(target) => {
                    const selects = Array.from(document.querySelectorAll('select'));
                    for (const sel of selects) {
                        const opt = Array.from(sel.options).find(o => o.text.toLowerCase().includes(target));
                        if (opt) {
                            sel.value = opt.value;
                            sel.dispatchEvent(new Event('change', { bubbles: true }));
                            return true;
                        }
                    }
                    return false;
                }""", target_val)
                await asyncio.sleep(1.0)

            elif step.action == "press_enter":
                await page.keyboard.press("Enter")
                await asyncio.sleep(2.0)
            elif step.action == "scroll":
                await page.mouse.wheel(0, 500)
                await asyncio.sleep(1.2)

        shot_path = f"universal_{self.user_id}_{tag}.png"
        try:
            await page.screenshot(path=shot_path, full_page=False)
        except Exception:
            shot_path = ""
        return {
            "status": last_status,
            "url": page.url,
            "screenshot": shot_path,
            "note": last_reason,
            "pending_action": pending_action,
        }

    async def run_vision_agent(
        self,
        url: str,
        goal: str,
        max_steps: int = 18,
        secret_map: dict | None = None,
        allow_high_risk: bool = False,
        profile: dict | None = None,
    ) -> dict:
        await self.start()
        tab = await self.get_or_create_domain_tab(url) if url else self.page
        self.page = tab
        return await self.run_vision_agent_on_page(
            tab,
            url,
            goal,
            max_steps=max_steps,
            secret_map=secret_map,
            allow_high_risk=allow_high_risk,
            tag="main",
            profile=profile,
        )

    async def complete_mmt_otp_and_search(self, otp: str, query_info: dict) -> dict:
        await self.submit_otp(otp, "")
        await asyncio.sleep(2.0)
        return await self.check_seat_availability("hotel_check", query_info)

    async def check_seat_availability(self, mode: str, query_info: dict) -> dict:
        await self.start()
        src = (query_info.get("source_city") or "").strip()
        dst = (query_info.get("dest_city") or "").strip()
        start_iso = query_info.get("checkin_date_iso") or ""
        end_iso = query_info.get("checkout_date_iso") or ""
        adults = int(query_info.get("adults_count") or 1)
        rooms = int(query_info.get("rooms_count") or 1)
        profile = query_info.get("traveler_profile") or {}
        selected_opt = query_info.get("selected_option") or {}
        spec = query_info.get("specific_name") or selected_opt.get("title") or ""
        prefs = query_info.get("preferences") or {}

        mode_to_vertical = {
            "hotel_check": "hotels",
            "bus_check": "buses",
            "cab_check": "cabs",
            "flight_check": "flights",
            "train_check": "trains",
        }
        vertical = mode_to_vertical.get(mode, "trains")

        return await self.run_mmt_end_to_end_segment(
            vertical=vertical,
            origin=src,
            destination=dst,
            start_iso=start_iso,
            end_iso=end_iso,
            adults=adults,
            rooms=rooms,
            profile=profile,
            tag=vertical,
            target_title=spec,
            selected_option=selected_opt,
            preferences=prefs,
            pickup_address=query_info.get("pickup_address", ""),
            cab_package=query_info.get("cab_package", "8 Hour-80 Kms"),
        )

    async def close(self):
        try:
            if self.context:
                await self.context.close()
            if self.pw:
                await self.pw.stop()
        except Exception:
            pass
        self.context = None
        self.pw = None
        self.page = None


from browser_legacy_methods import attach_legacy_methods as _attach_legacy_methods
_attach_legacy_methods(UserBrowserSession)