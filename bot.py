import os
import uuid
import imaplib
import re
import email
import asyncio
import logging
import json
from typing import Optional
from urllib.parse import quote, urlencode, parse_qs, urlparse
from datetime import datetime, timedelta
import qrcode
from dotenv import load_dotenv
from pydantic import BaseModel
from google import genai
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto
from telegram.ext import (
    ApplicationBuilder,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

from session_manager import SESSION_MANAGER
import sentinel_guard
import vault_db
import ai_parser
import google_workspace
import price_monitor
import mmt_exact
from live_travel_scraper import (
    fetch_live_trains,
    fetch_live_hotels,
    fetch_live_buses,
    fetch_live_cabs,
    fetch_live_flights,
)
from browser_worker import UserBrowserSession
from vault_server import (
    create_upi_redirect_link,
    register_user_browser,
    create_live_session_link,
)
from train_cards import generate_train_flashcard_images
from travel_cards import (
    generate_flight_flashcard_images,
    generate_cab_flashcard_images,
    generate_hotel_flashcard_images,
    generate_bus_flashcard_images,
    get_mmt_card_screenshots,
)

load_dotenv()
logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)

ai_client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

USER_STATE = {}
USER_BROWSERS = {}
PENDING_TRIP_SLOTS: dict[int, dict] = {}

DIRECT_PLATFORM_URLS = {
    "makemytrip": "https://www.makemytrip.com/",
    "flights": "https://www.makemytrip.com/flights/",
    "hotels": "https://www.makemytrip.com/hotels/",
    "trains": "https://www.makemytrip.com/railways/",
    "buses": "https://www.makemytrip.com/bus-tickets/",
    "cabs": "https://www.makemytrip.com/cabs/",
    "holiday_packages": "https://www.makemytrip.com/holidays-india/",
}


class TripSlots(BaseModel):
    origin_city: Optional[str] = None
    destination_region: Optional[str] = None
    start_date_iso: Optional[str] = None   # e.g., "2027-01-08"
    end_date_iso: Optional[str] = None     # e.g., "2027-01-15"
    adults: Optional[int] = None
    children: Optional[int] = None
    rooms: Optional[int] = None
    budget_inr: Optional[int] = None
    transport_pref: Optional[str] = None   # "bus" | "train" | "flight" | "any"


def get_missing_trip_questions(slots: TripSlots) -> list[str]:
    questions = []
    if not slots.origin_city:
        questions.append("1. **Departure city:** Where are you travelling from? (e.g., Delhi, Indore, Bhopal, Chandigarh)")
    if not slots.adults:
        questions.append("2. **Travellers:** How many people are going? (and how many rooms?)")
    if not slots.start_date_iso or not slots.end_date_iso:
        questions.append("3. **Dates:** What are your exact travel dates?")
    if not slots.budget_inr:
        questions.append("4. **Budget:** Is your budget total for everyone or per person?")
    return questions


def _extract_travel_prefs(parsed: dict, original_text: str = "") -> dict:
    """Extracts budget, departure-hour, berth preference, quota, and traveller counts from parsed/raw input."""
    combined = f"{original_text or ''} {parsed.get('budget') or ''} {parsed.get('task_instruction') or ''}".lower()

    max_price = parsed.get("max_price_inr")
    if not max_price:
        raw_bud = str(parsed.get("budget") or "").replace(",", "")
        m_bud = re.search(r"(\d{3,6})", raw_bud)
        if m_bud:
            max_price = int(m_bud.group(1))
        else:
            m_txt = re.search(
                r"(?:under|below|max|budget|upto|up to|<=|less than|within|ke andar)\s*(?:₹|rs\.?|inr)?\s*([0-9,]{3,6})",
                combined,
            )
            if not m_txt:
                m_txt = re.search(r"(?:₹|rs\.?|inr)\s*([0-9,]{3,6})\s*(?:tak|max|limit|budget)?", combined)
            if not m_txt:
                m_txt = re.search(r"\b([0-9,]{3,6})\s*(?:tak|ke andar)\b", combined)
            if m_txt:
                max_price = int(m_txt.group(1).replace(",", ""))

    dep_after = parsed.get("dep_after_hour")
    if dep_after is None:
        dep_after = parsed.get("departure_after_hour")
    if dep_after is None:
        if any(k in combined for k in ("raat", "night", "overnight", "late evening", "after 5", "after 6", "evening", "shaam")):
            dep_after = 17
        elif any(k in combined for k in ("afternoon", "dopahar")):
            dep_after = 12

    avoid_upper = bool(parsed.get("avoid_upper_berth"))
    if not avoid_upper:
        senior_hit = any(
            k in combined
            for k in (
                "lower berth", "avoid upper", "no upper", "upper nahi",
                "mom", "mother", "mummy", "maa", "dad", "father", "papa",
                "senior", "elderly",
            )
        )
        m_age = re.search(r"\b([6-9]\d)\s*(?:yo|y/o|yr|yrs|years?|year old|saal)\b", combined)
        avoid_upper = senior_hit or bool(m_age)

    quota = str(parsed.get("quota") or "").strip()
    if not quota and "tatkal" in combined:
        quota = "TQ"
    elif not quota and any(k in combined for k in ("senior citizen", "lower berth quota")):
        quota = "SS"

    adults = int(parsed.get("adults_count") or parsed.get("adults") or 1)
    rooms = int(parsed.get("rooms_count") or parsed.get("rooms") or 1)

    return {
        "max_price_inr": int(max_price) if max_price else None,
        "dep_after_hour": int(dep_after) if dep_after is not None else None,
        "avoid_upper_berth": avoid_upper,
        "berth_preference": "Lower" if avoid_upper else "",
        "quota": quota,
        "adults": adults,
        "rooms": rooms,
    }


def _resolve_iso_date_safe(raw_date: str) -> str:
    try:
        _, iso_date, _ = mmt_exact.parse_travel_date(raw_date or "")
        return iso_date
    except Exception:
        start_iso, _ = _extract_exact_travel_dates(raw_date or "")
        return start_iso or datetime.now().strftime("%Y-%m-%d")


async def _check_live_mmt_response(message_obj, data: dict | None, vertical_label: str) -> bool:
    if not data:
        await message_obj.reply_text(
            f"No live MakeMyTrip {vertical_label} options matched your filters/date. Try broadening the budget or time."
        )
        return False
    if data.get("error") == "DATE_MISMATCH":
        fallback_url = DIRECT_PLATFORM_URLS.get(vertical_label, "https://www.makemytrip.com/")
        await message_obj.reply_text(
            f"MakeMyTrip returned {data.get('actual_date', 'unknown')} instead of {data.get('expected_date', 'requested date')}. "
            f"Please tap retry or open directly: {data.get('mmt_url') or fallback_url}"
        )
        return False
    return True


async def _send_media_cards(message_obj, card_paths: list[str], fallback_data: dict, caption: str):
    valid_paths = [p for p in (card_paths or []) if p and os.path.exists(p)]
    if not valid_paths:
        valid_paths = get_mmt_card_screenshots(fallback_data)
    if not valid_paths:
        return

    media_group = []
    files_to_close = []
    try:
        for i, p in enumerate(valid_paths[:4]):
            f = open(p, "rb")
            files_to_close.append(f)
            media_group.append(InputMediaPhoto(media=f, caption=caption if i == 0 else None))
        await message_obj.reply_media_group(media=media_group)
    finally:
        for f in files_to_close:
            f.close()


async def _book_selected_option_with_mmt(
    message_obj,
    user_id: int,
    vertical: str,
    origin: str,
    dest: str,
    iso_date: str,
    checkout_iso: str,
    chosen_opt: dict,
    prefs: dict,
    display_title: str,
):
    state = get_state(user_id)
    browser = await _ensure_browser(user_id)
    if not getattr(browser, "context", None) or (
        hasattr(browser.context, "is_closed") and browser.context.is_closed()
    ):
        await browser.start()

    if getattr(browser, "context", None):
        session_page = await browser.context.new_page()
        await session_page.bring_to_front()
        browser.page = session_page
        tab_idx = len(browser.context.pages) - 1
    else:
        session_page = browser.page
        tab_idx = 0

    try:
        await mmt_exact.mmt_apply_stealth(session_page)
    except Exception:
        pass

    vault_profile = vault_db.get_traveler_profile(user_id)
    result = await mmt_exact.mmt_book_single_vertical(
        page=session_page,
        vertical=vertical,
        from_city=origin,
        to_city=dest,
        travel_iso=iso_date,
        checkout_iso=checkout_iso,
        profile=vault_profile,
        selected_option=chosen_opt,
        preferences=prefs,
    )
    res = result if isinstance(result, dict) else {}

    if res.get("error") == "DATE_MISMATCH":
        await message_obj.reply_text(
            f"MakeMyTrip returned {res.get('actual_date', 'unknown')} instead of {res.get('expected_date', iso_date)}. "
            f"Please retry or open directly: {res.get('mmt_url') or DIRECT_PLATFORM_URLS.get(vertical, 'https://www.makemytrip.com/')}"
        )
        return

    live_url = create_live_session_link(user_id, tab_idx=tab_idx)
    shot = res.get("screenshot", "")
    if shot and os.path.exists(shot):
        with open(shot, "rb") as photo:
            await message_obj.reply_photo(
                photo=photo,
                caption=res.get("note") or f"{display_title} — Ready on MakeMyTrip",
            )

    if res.get("status") == "OTP_REQUIRED":
        state["step"] = "WAITING_MMT_OTP"
        await message_obj.reply_text(
            "Enter the **MakeMyTrip OTP** sent to your mobile/email (your message will be auto-deleted):",
            parse_mode="Markdown",
        )
        return

    state["step"] = "IDLE"
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Open Pre-Filled Checkout (Safari / Remote View) ↗", url=live_url)]])
    await message_obj.reply_text(
        f"Pre-Filled {vertical.title()} Checkout Ready (works in Safari & any browser):\n{live_url}",
        disable_web_page_preview=True,
        reply_markup=kb,
    )


async def _extract_and_check_trip_slots(message_obj, user_id: int, user_text: str) -> Optional[TripSlots]:
    """
    Merges newly extracted trip details with previously stored partial slots.
    Includes automatic retry + fallback models to survive Gemini 503/429 spikes.
    """
    existing = PENDING_TRIP_SLOTS.get(user_id, {})
    today_str = datetime.now().strftime("%Y-%m-%d")
    prompt = (
        f"Today is {today_str}.\n"
        f"Previously collected slots: {json.dumps(existing)}\n"
        f"New user message: {user_text}\n"
        "Extract ONLY explicitly stated facts. Leave anything NOT mentioned as null. "
        "Convert relative dates like '8 jan se 15 jan' to future ISO dates (YYYY-MM-DD). "
        "NEVER guess origin_city='Delhi' or adults=2 or rooms=1 if the user didn't say it."
    )

    fallback_models = ["gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.0-flash"]
    resp = None
    last_err = None

    for model_name in fallback_models:
        for attempt in range(2):
            try:
                resp = ai_client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config={
                        "response_mime_type": "application/json",
                        "response_schema": TripSlots,
                    },
                )
                break
            except Exception as e:
                last_err = e
                err_str = str(e)
                if "503" in err_str or "UNAVAILABLE" in err_str or "429" in err_str:
                    await asyncio.sleep(1.5 * (attempt + 1))
                    continue
                break
        if resp is not None:
            break

    if resp is None:
        raise last_err or RuntimeError("All Gemini fallback models failed.")

    slots = TripSlots(**json.loads(resp.text))
    PENDING_TRIP_SLOTS[user_id] = slots.model_dump()

    missing = get_missing_trip_questions(slots)
    if missing:
        state = get_state(user_id)
        state["step"] = "TRIP_CLARIFYING"
        msg = (
            "Got it! Before I lock your itinerary & live prices, quick check:\n\n"
            + "\n".join(missing)
            + "\n\nReply here and I'll build the exact plan."
        )
        await message_obj.reply_text(msg, parse_mode="Markdown")
        return None

    PENDING_TRIP_SLOTS.pop(user_id, None)
    return slots


async def _ensure_browser(user_id: int) -> UserBrowserSession:
    session = await SESSION_MANAGER.get_or_create(user_id, UserBrowserSession)
    register_user_browser(user_id, session)
    return session


def get_state(user_id: int) -> dict:
    if user_id not in USER_STATE:
        saved_history = vault_db.get_chat_history(user_id, limit=20)
        USER_STATE[user_id] = {
            "step": "IDLE",
            "draft_order": None,
            "cart_result": None,
            "last_app": "blinkit",
            "trip_context": "",
            "trip_data": None,
            "selected_trip_indices": [],
            "last_train_query": {},
            "train_options": [],
            "train_prefs": {},
            "train_search_data": None,
            "travel_options": [],
            "travel_category": "",
            "travel_prefs": {},
            "last_travel_query": {},
            "last_travel_data": None,
            "pending_autofill_job": None,
            "pending_site_auth": None,
            "pending_universal": None,
            "skipped_sites": set(),
            "history": saved_history,
            "last_recommendations": "",
            "pending_order_context": "",
        }
    return USER_STATE[user_id]


def _record_chat(user_id: int, role: str, text: str):
    state = get_state(user_id)
    state.setdefault("history", []).append({"role": role, "text": text})
    if len(state["history"]) > 20:
        state["history"] = state["history"][-20:]
    vault_db.save_chat_message(user_id, role, text)


def generate_upi_qr(upi_uri: str, filename: str) -> str:
    img = qrcode.make(upi_uri)
    img.save(filename)
    return filename


def create_ics_file(title: str, start_iso: str, location: str, description: str, user_id: int) -> str:
    try:
        dt = datetime.fromisoformat(start_iso.replace("Z", ""))
    except Exception:
        dt = datetime.now() + timedelta(days=1)
    dt_end = dt + timedelta(hours=2)
    fmt = "%Y%m%dT%H%M%S"
    ics_content = (
        "BEGIN:VCALENDAR\nVERSION:2.0\nPRODID:-//Instinct AI//Assistant//EN\n"
        "BEGIN:VEVENT\n"
        f"DTSTART:{dt.strftime(fmt)}\n"
        f"DTEND:{dt_end.strftime(fmt)}\n"
        f"SUMMARY:{title}\n"
        f"LOCATION:{location}\n"
        f"DESCRIPTION:{description}\n"
        "END:VEVENT\nEND:VCALENDAR\n"
    )
    path = f"event_{user_id}.ics"
    with open(path, "w") as f:
        f.write(ics_content)
    return path


def _sanitize_url(raw_url: str) -> str:
    if not raw_url:
        return ""
    cleaned = raw_url.strip().strip('"').strip("'")
    m = re.search(r"https?://[^\s\"'<>]+", cleaned)
    if not m:
        return ""
    url = m.group(0).rstrip('"').rstrip("'")
    if url.count("http") > 1 or '"' in url or "'" in url:
        return ""
    return url


def _infer_site_key_and_url(option: dict, proposal: dict | None = None) -> tuple[str, str]:
    explicit_url = _sanitize_url(option.get("booking_url") or option.get("url") or "")
    if explicit_url and "makemytrip.com" in explicit_url.lower():
        return "makemytrip", explicit_url

    mode = (option.get("transport_mode") or "").lower().strip()
    cat = (option.get("category") or "").lower().strip()

    mode_to_key = {
        "bus": "buses",
        "buses": "buses",
        "train": "trains",
        "rail": "trains",
        "trains": "trains",
        "flight": "flights",
        "flights": "flights",
        "air": "flights",
        "cab": "cabs",
        "cabs": "cabs",
        "car": "cabs",
        "taxi": "cabs",
        "hotel": "hotels",
        "hotels": "hotels",
        "stay": "hotels",
        "resort": "hotels",
        "hostel": "hotels",
        "package": "holiday_packages",
        "holiday_package": "holiday_packages",
    }
    if mode in mode_to_key:
        return "makemytrip", DIRECT_PLATFORM_URLS[mode_to_key[mode]]

    if cat == "hotel":
        return "makemytrip", DIRECT_PLATFORM_URLS["hotels"]
    if cat in ("local_cab", "cab"):
        return "makemytrip", DIRECT_PLATFORM_URLS["cabs"]

    return "makemytrip", DIRECT_PLATFORM_URLS["makemytrip"]


def _extract_exact_travel_dates(raw_dates: str) -> tuple[str, str]:
    if not raw_dates:
        return "", ""
    now = datetime.now()
    iso_matches = re.findall(r"\b(20\d{2}-\d{2}-\d{2})\b", raw_dates)
    if len(iso_matches) >= 2:
        return iso_matches[0], iso_matches[1]
    if len(iso_matches) == 1:
        return iso_matches[0], ""

    month_map = {
        "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
        "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
        "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
        "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    }
    year_match = re.search(r"\b(20\d{2})\b", raw_dates)
    explicit_year = int(year_match.group(1)) if year_match else None

    found = []
    for day_str, mon_str in re.findall(
        r"\b(\d{1,2})\s*(?:st|nd|rd|th)?\s*(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t|tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b",
        raw_dates.lower(),
    ):
        d = int(day_str)
        m = month_map[mon_str]
        y = explicit_year or now.year
        try:
            cand = datetime(y, m, d)
            if not explicit_year and cand.date() < now.date():
                cand = datetime(y + 1, m, d)
            found.append(cand.strftime("%Y-%m-%d"))
        except ValueError:
            pass

    if len(found) >= 2:
        return found[0], found[1]
    if len(found) == 1:
        return found[0], ""
    return "", ""


async def _build_segment_goal_and_url(proposal: dict, option: dict, profile: dict) -> tuple[str, str]:
    cat = (option.get("category") or "").lower().strip()
    mode = (option.get("transport_mode") or "").lower().strip()
    title = option.get("title", "")
    subtitle = option.get("subtitle", "")
    origin = proposal.get("origin", "")
    dest = proposal.get("destination", "")
    dates = proposal.get("travel_dates", "")
    companions = proposal.get("companions", "1 Adult")

    start_iso, end_iso = _extract_exact_travel_dates(dates)
    if not start_iso:
        start_iso = proposal.get("checkin_date_iso") or ""
    if not end_iso:
        end_iso = proposal.get("checkout_date_iso") or ""

    start_human = datetime.strptime(start_iso, "%Y-%m-%d").strftime("%d %b %Y") if start_iso else dates
    end_human = datetime.strptime(end_iso, "%Y-%m-%d").strftime("%d %b %Y") if end_iso else dates

    _, start_url = _infer_site_key_and_url(option, proposal)
    if "makemytrip.com/bus/" in start_url.lower() and "bus-tickets" not in start_url.lower():
        start_url = "https://www.makemytrip.com/bus-tickets/"

    if cat == "outbound":
        route_phrase = f"From='{origin}' To='{dest}' on Departure Date='{start_human}' ({start_iso})"
    elif cat == "return":
        route_phrase = f"From='{dest}' To='{origin}' on Departure Date='{end_human}' ({end_iso})"
    elif cat == "hotel":
        route_phrase = f"City/Hotel='{dest}' Check-in='{start_human}' ({start_iso}) Check-out='{end_human}' ({end_iso})"
    else:
        route_phrase = f"In/From='{dest}' Date='{start_human}' ({start_iso}) Return='{end_human}' ({end_iso})"

    goal = (
        f"You are on MakeMyTrip booking '{title}' ({subtitle}) [mode='{mode or cat}']. "
        f"EXACT SEARCH PARAMETERS (DO NOT keep today's/tomorrow's default date): {route_phrase}, Guests='{companions}'. "
        f"1. Enter the exact From/To city or Hotel name and pick the exact calendar date '{start_human}' "
        f"{f'and return/check-out date {end_human}' if cat in ('hotel', 'local_cab') and end_iso else ''}. "
        f"2. If a Rooms & Guests popup is open, click the blue 'APPLY' button first. "
        f"3. Always click the blue 'SEARCH' button to load live results. "
        f"4. Select the matching option '{title}' ({subtitle}) if visible. "
        f"5. Fill traveler details if on checkout: Name='{profile['full_name']}', Age='{profile['age']}', "
        f"Gender='{profile['gender']}', Phone='{{{{VAULT_PHONE}}}}', Email='{{{{VAULT_EMAIL}}}}'. "
        f"6. STOP right at the final Pay button without completing payment."
    )
    return start_url, goal


async def send_welcome_and_vault(update: Update, user_id: int):
    get_state(user_id)["step"] = "IDLE"
    vault_url = vault_db.generate_vault_link(user_id)
    text = (
        "Welcome to **Instinct AI** — your universal multimodal action assistant.\n\n"
        "**Step 1 — Save your Traveler Profile & accounts once in your Encrypted Vault (expires in 30 mins):**\n"
        f"{vault_url}\n"
        "*(Store Traveler Profile, MakeMyTrip, Gmail & UPI ID once so forms auto-fill up to the Pay button.)*\n\n"
        "**What you can ask me to do:**\n"
        "• **Zero-Entry Trip Planner:** *\"Plan a 3-day trip to Goa from Mumbai under ₹29,000\"*\n"
        "• **Book any flight, hotel, train, bus, cab, or holiday package** on MakeMyTrip\n"
        "• **Price Alerts:** *\"Alert me if Mumbai to Goa flights drop under ₹4,500\"* (`/alerts`)\n"
        "• **Google Workspace Sync:** `/sync` to connect Gmail & Calendar travel grounding\n"
        "• `/followups` (unpaid bill splits) | `/wipe` (erase all Vault & browser data)"
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    args = context.args or []

    if args and args[0].startswith("inv_"):
        ok, msg, inviter_id = vault_db.claim_invite_code(args[0], user_id)
        if ok:
            await update.message.reply_text(f"🎉 **{msg}**", parse_mode="Markdown")
            if inviter_id:
                try:
                    await context.bot.send_message(
                        chat_id=inviter_id,
                        text=f"🎉 A friend just joined using your invite link (`{args[0]}`)!",
                        parse_mode="Markdown",
                    )
                except Exception:
                    pass
        else:
            await update.message.reply_text(f"⚠️ {msg}")

    vault_db.init_db()
    await send_welcome_and_vault(update, update.effective_user.id)


async def vault_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await send_welcome_and_vault(update, update.effective_user.id)


async def alerts_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    alerts = price_monitor.list_user_alerts(user_id)
    if not alerts:
        await update.message.reply_text(
            "No active price alerts yet.\nTry: *\"Alert me if Delhi to Goa flights drop below ₹4,500\"*",
            parse_mode="Markdown",
        )
        return
    lines = ["**Your Active Price Monitor Alerts:**"]
    buttons = []
    for a in alerts:
        route = f"{a['origin']} → {a['destination']}" if a.get("origin") else a["destination"]
        last_str = f" | Last: ₹{int(a['last_price_inr']):,}" if a.get("last_price_inr") else ""
        lines.append(f"• **#{a['id']} ({a['vertical'].upper()})** {route} ({a['travel_date'] or 'Upcoming'}) — Target: **₹{int(a['target_price_inr']):,}**{last_str}")
        buttons.append([InlineKeyboardButton(f"Stop Alert #{a['id']}", callback_data=f"stop_alert_{a['id']}")])
    await update.message.reply_text(
        "\n".join(lines),
        parse_mode="Markdown",
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def sync_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not google_workspace.is_google_oauth_configured():
        await update.message.reply_text(
            "Google OAuth is not configured yet. Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env`.",
            parse_mode="Markdown",
        )
        return

    vault = vault_db.get_vault_entries(user_id, mask=False)
    if not vault.get("google_oauth", {}).get("refresh_token"):
        oauth_url = google_workspace.build_google_oauth_url(user_id)
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Connect Google Gmail & Calendar ↗", url=oauth_url)]])
        await update.message.reply_text(
            "**Connect Google Workspace**\n"
            "Authorize read-only Gmail travel confirmations & Google Calendar sync so Instinct AI automatically knows your bookings and schedule.",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        return

    await update.message.reply_text("Syncing your Gmail travel confirmations & upcoming Google Calendar events...")
    summary = await google_workspace.get_workspace_grounding_summary(user_id)
    await update.message.reply_text(f"**Google Workspace Sync Complete**\n\n{summary}", parse_mode="Markdown")


async def wipe_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_id in USER_BROWSERS:
        await USER_BROWSERS[user_id].close()
        del USER_BROWSERS[user_id]
    vault_db.wipe_user_data(user_id)
    USER_STATE.pop(user_id, None)
    PENDING_TRIP_SLOTS.pop(user_id, None)
    await update.message.reply_text(
        "**1-Tap Wipe Complete:** Deleted your encrypted Vault credentials, split ledger, price alerts, and isolated Chrome browser profile.",
        parse_mode="Markdown",
    )


async def followups_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    pending = vault_db.get_pending_followups(user_id)
    if not pending:
        await update.message.reply_text("No pending bill split follow-ups right now.")
        return
    lines = ["**Pending Split Bill Follow-Ups:**"]
    for p in pending:
        upi_uri = f"upi://pay?pa={quote(p['upi_id'])}&pn={quote(p['friend_name'])}&am={p['amount']:.2f}&cu=INR&tn={quote(p['note'])}"
        lines.append(f"• **{p['friend_name']}** owes **₹{p['amount']:.2f}** ({p['note']})\n  Pay link: `{upi_uri}`")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


def _ensure_amount_in_upi_uri(upi_uri: str, num_amt: str) -> str:
    if not upi_uri or not num_amt:
        return upi_uri
    parsed = urlparse(upi_uri)
    qs = parse_qs(parsed.query)
    if "am" not in qs or not qs["am"][0]:
        qs["am"] = [num_amt]
    if "cu" not in qs:
        qs["cu"] = ["INR"]
    new_query = urlencode({k: v[0] for k, v in qs.items()})
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{new_query}"


async def send_universal_checkout_handoff(message_obj, user_id: int, site_name: str, res: dict):
    browser = await _ensure_browser(user_id)
    tab_idx = len(browser.context.pages) - 1 if getattr(browser, "context", None) and browser.context.pages else 0
    live_url = create_live_session_link(user_id, tab_idx=tab_idx)

    amt_label = res.get("detected_amount", "See Checkout Total")
    num_amt = res.get("numeric_amount", "")
    upi_uri = res.get("upi_uri", "")

    if os.path.exists(res.get("screenshot", "")):
        with open(res["screenshot"], "rb") as photo:
            await message_obj.reply_photo(
                photo=photo,
                caption=f"{site_name.title()} — Cart / Checkout Ready ({amt_label})",
            )

    buttons = []
    pay_lines = [f"{site_name.title()} Checkout Ready ({amt_label})"]
    if upi_uri:
        target_upi = _ensure_amount_in_upi_uri(upi_uri, num_amt)
        one_tap_url = create_upi_redirect_link(target_upi, site_name.title(), amt_label)
        buttons.append([InlineKeyboardButton(f"Pay {amt_label} via GPay / PhonePe / UPI", url=one_tap_url)])
        pay_lines.append(f"• 1-Tap UPI Link: {one_tap_url}")

    buttons.append([InlineKeyboardButton("Open Checkout to Pay by Card / UPI / COD ↗", url=live_url)])
    pay_lines.append(f"• Card / NetBanking / Live Checkout Link:\n{live_url}")

    await message_obj.reply_text(
        "\n".join(pay_lines),
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(buttons),
    )


async def _send_hotel_browser_result(message_obj, user_id: int, res: dict):
    state = get_state(user_id)
    browser = await _ensure_browser(user_id)
    tab_idx = len(browser.context.pages) - 1 if getattr(browser, "context", None) and browser.context.pages else 0
    live_url = create_live_session_link(user_id, tab_idx=tab_idx)

    if os.path.exists(res["screenshot"]):
        with open(res["screenshot"], "rb") as photo:
            await message_obj.reply_photo(photo=photo, caption=res["note"])

    if res.get("status") == "OTP_REQUIRED":
        state["step"] = "WAITING_MMT_OTP"
        await message_obj.reply_text(
            "Enter the **MakeMyTrip OTP** sent to your mobile/email (your message will be auto-deleted):",
            parse_mode="Markdown",
        )
    else:
        state["step"] = "IDLE"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Open Pre-Filled Checkout (Safari / Remote View) ↗", url=live_url)]])
        await message_obj.reply_text(
            f"Pre-Filled Hotel Booking & Payment Page Ready:\n{live_url}\n(Opens your live pre-filled server Chrome tab directly in Safari/any browser so all details remain filled.)",
            reply_markup=kb,
        )


async def _run_interactive_trip_planner(message_obj, user_id: int, raw_input_text: str):
    state = get_state(user_id)

    slots = await _extract_and_check_trip_slots(message_obj, user_id, raw_input_text)
    if slots is None:
        return

    confirmed_summary = (
        f"Origin: {slots.origin_city}\n"
        f"Destination: {slots.destination_region or 'Snowy Himachal'}\n"
        f"Dates: {slots.start_date_iso} to {slots.end_date_iso}\n"
        f"Travellers: {slots.adults} Adults, {slots.children or 0} Children, {slots.rooms or 1} Room(s)\n"
        f"Budget: ₹{slots.budget_inr}\n"
        f"Transport Preference: {slots.transport_pref or 'any'}\n"
        f"User Notes: {raw_input_text}"
    )
    await message_obj.reply_text("Analyzing seasonal weather, road risks, nearby attractions, budget & alternate routes...")
    proposal = ai_parser.generate_interactive_trip_proposal(confirmed_summary)

    proposal["origin"] = slots.origin_city
    proposal["checkin_date_iso"] = slots.start_date_iso
    proposal["checkout_date_iso"] = slots.end_date_iso
    proposal["travel_dates"] = f"{slots.start_date_iso} to {slots.end_date_iso}"
    proposal["companions"] = f"{slots.adults} Adults"

    from trip_pdf_builder import enrich_hotel_photos
    proposal = await enrich_hotel_photos(proposal)
    state["step"] = "IDLE"
    state["trip_context"] = ""
    trip_id = uuid.uuid4().hex[:10]
    vault_db.save_trip_proposal(user_id, trip_id, proposal)

    base_url = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    proposal_link = f"{base_url}/trip/view?tid={trip_id}"
    trip_title = proposal.get("trip_title", "Your Curated Trip Proposal")

    sa = proposal.get("seasonal_analysis") or {}
    advisory_lines = []
    if sa.get("travel_month_season"):
        advisory_lines.append(f"Season / Weather ({sa['travel_month_season']}): {sa.get('weather_assessment', '')}")
    for ex in (sa.get("excluded_places") or [])[:3]:
        advisory_lines.append(
            f"• Skip: {ex.get('place', '')} — {ex.get('reason', '')} (Visit {ex.get('recommended_instead', '')} instead)"
        )
    for alt in (sa.get("alternate_routes") or [])[:2]:
        advisory_lines.append(
            f"• Backup Route ({alt.get('risk_trigger', '')}): Avoid {alt.get('primary_route', '')} → Take {alt.get('alternate_route', '')}"
        )
    advisory_block = ("\n\n" + "\n".join(advisory_lines)) if advisory_lines else ""

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("Open Interactive Itinerary & Lock Options ↗", url=proposal_link)]
    ])

    await message_obj.reply_text(
        f"{trip_title}{advisory_block}\n\n"
        f"1. Tap below to compare & lock your transport, hotel, and local transfers on one screen.\n"
        f"2. Tap Finalize & Auto-Fill Booking Pages in Telegram — I will send 1-tap Auto-Fill buttons right here.\n\n"
        f"{proposal_link}",
        reply_markup=keyboard,
    )


class NormalizedSegment(BaseModel):
    vertical: str        # "trains" | "flights" | "buses" | "hotels" | "cabs"
    origin: str          # Searchable city/station name for MakeMyTrip (empty for hotels)
    destination: str     # Searchable city/station/hotel name for MakeMyTrip
    cab_trip_type: str   # "outstation_one_way" | "hourly" | "airport"


def _normalize_segment_for_mmt(proposal: dict, option: dict) -> NormalizedSegment:
    """Uses Gemini to derive the exact searchable MakeMyTrip route & vertical without hardcoding."""
    prompt = (
        f"Trip Origin: {proposal.get('origin', '')}\n"
        f"Trip Destination: {proposal.get('destination', '')}\n"
        f"Selected Option Category: {option.get('category', '')}\n"
        f"Selected Option Title: {option.get('title', '')}\n"
        f"Selected Option Subtitle: {option.get('subtitle', '')}\n"
        f"Transport Mode: {option.get('transport_mode', '')}\n\n"
        "Return the exact searchable MakeMyTrip parameters:\n"
        "- For trains/flights/buses, use the actual railhead/airport/city mentioned in the option title/subtitle "
        "(e.g. if title is 'Bhopal-Chandigarh Express' for a Shimla trip, origin='Bhopal', destination='Chandigarh').\n"
        "- For hotels, set vertical='hotels', origin='', destination='<Hotel Name>, <City>' or '<City>'.\n"
        "- For local sightseeing cabs within the destination city, set vertical='cabs', cab_trip_type='hourly', origin='<Destination City>', destination='<Destination City>'."
    )
    try:
        resp = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=prompt,
            config={
                "response_mime_type": "application/json",
                "response_schema": NormalizedSegment,
            },
        )
        return NormalizedSegment(**json.loads(resp.text))
    except Exception:
        cat = (option.get("category") or "").lower()
        mode = (option.get("transport_mode") or "").lower()
        orig = proposal.get("origin", "")
        dest = proposal.get("destination", "")
        if cat == "hotel" or mode in ("hotel", "stay"):
            return NormalizedSegment(vertical="hotels", origin="", destination=dest, cab_trip_type="outstation_one_way")
        if cat in ("local_cab", "cab") or mode in ("cab", "taxi"):
            return NormalizedSegment(vertical="cabs", origin=dest, destination=dest, cab_trip_type="hourly")
        v = "flights" if "flight" in mode else ("buses" if "bus" in mode else "trains")
        if cat == "return":
            return NormalizedSegment(vertical=v, origin=dest, destination=orig, cab_trip_type="outstation_one_way")
        return NormalizedSegment(vertical=v, origin=orig, destination=dest, cab_trip_type="outstation_one_way")


async def _execute_all_trip_segments_autofill(message_obj, user_id: int, proposal: dict, ordered_options: list[dict]):
    browser = await _ensure_browser(user_id)
    if not getattr(browser, "context", None) or (
        hasattr(browser.context, "is_closed") and browser.context.is_closed()
    ):
        await browser.start()

    profile = vault_db.get_traveler_profile(user_id)
    start_iso = proposal.get("checkin_date_iso") or ""
    end_iso = proposal.get("checkout_date_iso") or ""
    if not start_iso:
        start_iso, end_iso = _extract_exact_travel_dates(proposal.get("travel_dates", ""))

    m_adults = re.search(r"(\d+)", str(proposal.get("companions") or "1"))
    adults = int(m_adults.group(1)) if m_adults else 1

    await message_obj.reply_text(
        f"⚡ Running intelligent End-to-End MakeMyTrip booking for {len(ordered_options)} segments...\n"
        f"• Exact dates: {start_iso} → {end_iso}\n"
        f"• Sequential focused tabs (no focus collisions) + Vision self-healing\n"
        f"• Injecting encrypted Vault details & stopping at Pay button"
    )

    results = []
    for seg_idx, option in enumerate(ordered_options, start=1):
        norm = _normalize_segment_for_mmt(proposal, option)
        cat = (option.get("category") or "").lower().strip()
        seg_start = end_iso or start_iso if cat == "return" else start_iso
        seg_end = end_iso if norm.vertical == "hotels" else ""

        res = await browser.run_mmt_end_to_end_segment(
            vertical=norm.vertical,
            origin=norm.origin,
            destination=norm.destination,
            start_iso=seg_start,
            end_iso=seg_end,
            adults=adults,
            rooms=1,
            profile=profile,
            tag=f"seg{seg_idx}",
            cab_trip_type=norm.cab_trip_type,
            target_title=option.get("title", ""),
        )
        results.append((seg_idx, option, res))

    ok_count = sum(1 for _, _, r in results if r.get("status") not in ("ERROR", "STUCK_HOMEPAGE"))
    summary_lines = [
        f"✅ {ok_count}/{len(ordered_options)} Payment Links Ready!\n"
        f"• Encrypted Vault Profile: {profile['full_name']} (Hard-stopped at Pay)"
    ]
    url_buttons = []

    for seg_idx, option, res in results:
        cat_label = option.get("category", "").replace("_", " ").title()
        title = option.get("title", "Segment")
        tab_idx = res.get("tab_idx", 0)
        live_tab_url = create_live_session_link(user_id, tab_idx=tab_idx)
        vault_tag = " • Vault Filled ✓" if res.get("vault_filled") else ""
        status_tag = " (Review in Browser)" if res.get("status") in ("ERROR", "STUCK_HOMEPAGE") else ""

        if os.path.exists(res.get("screenshot", "")):
            with open(res["screenshot"], "rb") as photo:
                await message_obj.reply_photo(
                    photo=photo,
                    caption=f"Ready — {cat_label}: {title}{vault_tag}{status_tag}",
                )

        summary_lines.append(f"{seg_idx}. {cat_label} ({title}){status_tag}:\n{live_tab_url}")
        url_buttons.append([InlineKeyboardButton(f"Pay Now — {cat_label} ↗", url=live_tab_url)])

    await message_obj.reply_text(
        "\n\n".join(summary_lines),
        disable_web_page_preview=True,
        reply_markup=InlineKeyboardMarkup(url_buttons) if url_buttons else None,
    )


async def _run_batch_with_auth_gate(message_obj, user_id: int, tid: str):
    state = get_state(user_id)
    session = vault_db.get_trip_proposal(tid)
    if not session:
        await message_obj.reply_text("Trip session expired. Please generate a new itinerary.")
        return

    profile = vault_db.get_traveler_profile(user_id)
    if not profile.get("has_profile"):
        state["step"] = "WAITING_TRAVELER_PROFILE"
        state["pending_autofill_job"] = {"tid": tid}
        await message_obj.reply_text(
            "**Traveler Details Needed Before Auto-Fill**\n"
            "I didn't find your Traveler Profile in the Vault yet. Reply with one line in this format:\n"
            "`Full Name | Phone | Email | Age | Gender`\n"
            "*(Example: `Akhilesh Sharma | 9876543210 | akhilesh@gmail.com | 25 | Male`)*\n\n"
            "I will encrypt it in your Vault and **automatically continue** signing in & filling all tabs!",
            parse_mode="Markdown",
        )
        return

    proposal = session["proposal"]
    selected_ids = session.get("selected_ids") or []
    all_opts = proposal.get("options", [])
    category_order = ["outbound", "hotel", "local_cab", "return"]

    ordered_options = []
    if selected_ids:
        for cat in category_order:
            match = next((o for o in all_opts if o["id"] in selected_ids and o.get("category") == cat), None)
            if match:
                ordered_options.append(match)
    if not ordered_options:
        for cat in category_order:
            match = next((o for o in all_opts if o.get("category") == cat), None)
            if match:
                ordered_options.append(match)

    browser = await _ensure_browser(user_id)
    await browser.start()
    vault = vault_db.get_vault_entries(user_id, mask=False)
    skipped = state.setdefault("skipped_sites", set())

    checked_sites = set()
    for opt in ordered_options:
        site_key, entry_url = _infer_site_key_and_url(opt, proposal)
        if site_key in ("train_partner",) or site_key in skipped or site_key in checked_sites:
            continue
        checked_sites.add(site_key)
        site_label = opt.get("booking_platform") or site_key.title()
        cred = vault.get(site_key)

        auth_res = await browser.verify_or_login_site(site_label, entry_url, cred)
        if auth_res["status"] == "NEED_CREDENTIALS":
            state["step"] = "WAITING_SITE_CREDENTIALS"
            state["pending_autofill_job"] = {"tid": tid}
            state["pending_site_auth"] = {
                "site_key": site_key,
                "site_label": site_label,
                "entry_url": entry_url,
            }
            if os.path.exists(auth_res.get("screenshot", "")):
                with open(auth_res["screenshot"], "rb") as ph:
                    await message_obj.reply_photo(photo=ph, caption=f"{site_label} requires sign-in")
            await message_obj.reply_text(
                f"**Sign-In Required for {site_label}**\n"
                f"Reply with your **{site_label}** login in this format (encrypted & auto-deleted):\n"
                "`username_or_phone | password`\n"
                "*(Or reply `skip` to continue without signing in on this site.)*",
                parse_mode="Markdown",
            )
            return

        if auth_res["status"] == "OTP_REQUIRED":
            state["step"] = "WAITING_SITE_OTP"
            state["pending_autofill_job"] = {"tid": tid}
            state["pending_site_auth"] = {
                "site_key": site_key,
                "site_label": site_label,
                "entry_url": entry_url,
            }
            if os.path.exists(auth_res.get("screenshot", "")):
                with open(auth_res["screenshot"], "rb") as ph:
                    await message_obj.reply_photo(photo=ph, caption=f"{site_label} OTP screen")
            await message_obj.reply_text(
                f"Enter the **OTP** sent by **{site_label}** (your message will be auto-deleted):",
                parse_mode="Markdown",
            )
            return

    await _execute_all_trip_segments_autofill(message_obj, user_id, proposal, ordered_options)


async def _execute_trip_segment_autofill(message_obj, user_id: int, proposal: dict, option: dict):
    browser = await _ensure_browser(user_id)
    await browser.start()

    profile = vault_db.get_traveler_profile(user_id)
    new_tab = await browser.context.new_page()
    await new_tab.bring_to_front()
    browser.page = new_tab
    tab_idx = len(browser.context.pages) - 1

    start_url, goal = await _build_segment_goal_and_url(proposal, option, profile)
    res = await browser.run_vision_agent_on_page(
        new_tab, start_url, goal, max_steps=18, keep_other_tabs=True, profile=profile
    )
    live_url = create_live_session_link(user_id, tab_idx=tab_idx)

    if os.path.exists(res["screenshot"]):
        with open(res["screenshot"], "rb") as photo:
            await message_obj.reply_photo(
                photo=photo,
                caption=f"Pre-Filled Checkout Ready: {option.get('title','')} — verify details and tap Pay.",
            )

    kb = InlineKeyboardMarkup([[InlineKeyboardButton("Open Pre-Filled Checkout (Safari / Remote View) ↗", url=live_url)]])
    await message_obj.reply_text(
        f"Zero-Entry Checkout Ready for {option.get('title','')}\n"
        f"• Auto-Filled Traveler: {profile['full_name']} ({profile['phone'] or 'Saved Session'})\n"
        f"• Live Pre-Filled Checkout Link (works in Safari & any browser):\n{live_url}",
        disable_web_page_preview=True,
        reply_markup=kb,
    )


async def route_parsed_intent(message_obj, user_id: int, parsed: dict, original_text: str = ""):
    state = get_state(user_id)
    intent = parsed.get("intent", "recommendation_chat")

    if intent == "price_alert_create":
        vertical = (parsed.get("vertical") or "flight").lower().strip()
        src = parsed.get("source_city") or parsed.get("origin") or ""
        dst = parsed.get("dest_city") or parsed.get("destination") or ""
        dt = parsed.get("travel_date") or parsed.get("travel_dates") or ""
        target = int(parsed.get("target_price_inr") or 0)

        if not dst or target <= 0:
            await message_obj.reply_text(
                "To set a price alert, include the **destination** and **target INR price**.\n"
                "Example: *\"Alert me if Mumbai to Goa flights drop under ₹4,500\"*",
                parse_mode="Markdown",
            )
            return

        alert_id = price_monitor.create_price_alert(
            user_id=user_id,
            vertical=vertical,
            destination=dst,
            target_price_inr=target,
            origin=src,
            travel_date=dt,
        )
        route = f"{src} → {dst}" if src else dst
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(f"Stop Alert #{alert_id}", callback_data=f"stop_alert_{alert_id}")]])
        await message_obj.reply_text(
            f"**Price Alert #{alert_id} Active!**\n"
            f"• **Type:** {vertical.upper()}\n"
            f"• **Route / Stay:** {route} ({dt or 'Upcoming'})\n"
            f"• **Target:** ₹{target:,}\n\n"
            "I'll monitor fares in the background and ping you the moment it drops. Use `/alerts` anytime to manage.",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        return

    if intent == "workspace_sync":
        if not google_workspace.is_google_oauth_configured():
            await message_obj.reply_text(
                "Google OAuth is not configured yet. Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` in `.env`.",
                parse_mode="Markdown",
            )
            return
        vault = vault_db.get_vault_entries(user_id, mask=False)
        if not vault.get("google_oauth", {}).get("refresh_token"):
            oauth_url = google_workspace.build_google_oauth_url(user_id)
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("Connect Google Gmail & Calendar ↗", url=oauth_url)]])
            await message_obj.reply_text(
                "Tap below to connect your **Google Gmail & Calendar** so I can ground itineraries with your existing bookings and schedule.",
                parse_mode="Markdown",
                reply_markup=kb,
            )
            return
        await message_obj.reply_text("Syncing Gmail travel confirmations & Google Calendar...")
        summary = await google_workspace.get_workspace_grounding_summary(user_id)
        await message_obj.reply_text(f"**Google Workspace Sync Complete**\n\n{summary}", parse_mode="Markdown")
        return

    if intent == "recommendation_chat":
        reply = ai_parser.answer_recommendation_chat(
            original_text,
            state.get("history", []),
            state.get("last_recommendations", ""),
        )
        state["last_recommendations"] = reply
        _record_chat(user_id, "assistant", reply)
        state["step"] = "IDLE"
        await message_obj.reply_text(reply, parse_mode="Markdown")
        return

    if intent == "trip_planner":
        summary_input = original_text or (
            f"Origin: {parsed.get('origin','')}, Destination: {parsed.get('destination','')}, "
            f"Dates: {parsed.get('travel_dates','')}, Budget: {parsed.get('budget','')}, "
            f"Companions: {parsed.get('companions','')}, Details: {parsed.get('task_instruction','')}"
        )
        await _run_interactive_trip_planner(message_obj, user_id, summary_input)
        return

    if intent == "account_login":
        app_name = (parsed.get("target_site_name") or parsed.get("app") or "makemytrip").lower().strip()
        target_url = parsed.get("target_site_url") or ""
        vault = vault_db.get_vault_entries(user_id, mask=False)
        cred = vault.get(app_name)

        if not cred or not cred.get("identifier"):
            link = vault_db.generate_vault_link(user_id)
            await message_obj.reply_text(
                f"No **{app_name.title()}** credentials found in your Encrypted Vault yet. Save them once here:\n{link}",
                parse_mode="Markdown",
            )
            return

        await message_obj.reply_text(
            f"Opening **{app_name.title()}** in Chrome and entering your Encrypted Vault credentials...",
            parse_mode="Markdown",
        )
        browser = await _ensure_browser(user_id)
        status = await browser.ensure_logged_in(app_name, cred, target_url=target_url)

        shot = f"login_{user_id}.png"
        await browser.page.screenshot(path=shot, full_page=False)
        if os.path.exists(shot):
            with open(shot, "rb") as photo:
                await message_obj.reply_photo(photo=photo, caption=f"{app_name.title()} Sign-In Screen ({status})")

        if status == "OTP_REQUIRED":
            state["step"] = "WAITING_LOGIN_OTP"
            state["last_app"] = app_name
            await message_obj.reply_text(
                f"Enter the **{app_name.title()} OTP** sent to your mobile/email (your message will be auto-deleted):",
                parse_mode="Markdown",
            )
        elif status == "CAPTCHA_OR_SUBMIT_REQUIRED":
            state["step"] = "IDLE"
            await message_obj.reply_text(
                f"Credentials entered on **{app_name.title()}** in Chrome — complete CAPTCHA/submit in the browser window.",
                parse_mode="Markdown",
            )
        else:
            state["step"] = "IDLE"
            await message_obj.reply_text(
                f"**Signed into {app_name.title()}** in your persistent Chrome profile!",
                parse_mode="Markdown",
            )
        return

    if intent == "universal_web_action":
        site_name = (parsed.get("target_site_name") or "Amazon").strip()
        raw_site_url = (parsed.get("target_site_url") or "").strip()
        task_instruction = (parsed.get("task_instruction") or original_text or f"Buy on {site_name}").strip()

        state["pending_order_context"] = f"{site_name}: {task_instruction}"

        site_key = "".join(ch for ch in site_name.lower() if ch.isalnum())
        direct_sites = {
            "amazon": "https://www.amazon.in",
            "flipkart": "https://www.flipkart.com",
            "myntra": "https://www.myntra.com",
            "ajio": "https://www.ajio.com",
            "blinkit": "https://blinkit.com",
            "zepto": "https://www.zeptonow.com",
            "irctc": "https://irctc.co.in",
            "makemytrip": "https://makemytrip.com",
            "booking": "https://booking.com",
            "bookmyshow": "https://bookmyshow.com",
        }
        site_url = (
            raw_site_url
            if raw_site_url.startswith("http")
            else direct_sites.get(site_key, f"https://www.{site_key}.com")
        )
        profile = vault_db.get_traveler_profile(user_id)
        vault = vault_db.get_vault_entries(user_id, mask=False)

        browser = await _ensure_browser(user_id)
        await browser.start()

        if site_url.startswith("http"):
            auth_res = await browser.verify_or_login_site(site_name, site_url, vault.get(site_key))
            if auth_res.get("status") == "OTP_REQUIRED":
                state["step"] = "WAITING_UNIVERSAL_OTP"
                state["pending_universal"] = {
                    "site_name": site_name,
                    "url": site_url,
                    "goal": task_instruction,
                }
                if os.path.exists(auth_res.get("screenshot", "")):
                    with open(auth_res["screenshot"], "rb") as photo:
                        await message_obj.reply_photo(photo=photo, caption=f"{site_name.title()} — OTP Required")
                await message_obj.reply_text(
                    f"Enter the OTP sent by {site_name.title()} — I will submit it and continue adding your item to cart."
                )
                return

        await message_obj.reply_text(
            f"Searching **{site_name.title()}** for **{task_instruction}**, adding to cart, and preparing payment...",
            parse_mode="Markdown",
        )
        res = await browser.universal_buy_and_checkout(
            site_name=site_name,
            site_url=site_url,
            task_instruction=task_instruction,
            profile=profile,
            max_steps=20,
        )

        _record_chat(user_id, "assistant", f"Ordered/opened on {site_name}: {task_instruction} (status: {res['status']})")

        if res.get("status") == "OTP_REQUIRED":
            if os.path.exists(res.get("screenshot", "")):
                with open(res["screenshot"], "rb") as photo:
                    await message_obj.reply_photo(photo=photo, caption=f"{site_name.title()} — OTP Required")
            state["step"] = "WAITING_UNIVERSAL_OTP"
            state["pending_universal"] = {
                "site_name": site_name,
                "url": res.get("url") or site_url,
                "goal": task_instruction,
            }
            await message_obj.reply_text(
                f"Enter the OTP sent by {site_name.title()} — I will submit it and continue adding your item to cart."
            )
            return

        await send_universal_checkout_handoff(message_obj, user_id, site_name, res)
        return

    if intent == "bill_split":
        vault = vault_db.get_vault_entries(user_id, mask=False)
        my_upi = next((v.get("upi_id") for v in vault.values() if v.get("upi_id")), "merchant@upi")
        merchant = parsed.get("merchant_name") or "Restaurant Bill"
        total = parsed.get("total_amount", 0.0)
        splits = parsed.get("splits", [])

        lines = [f"**Itemized Bill Split — {merchant} (Total: ₹{total:.2f})**\n"]
        for s in splits:
            amt = s["amount"]
            fname = s["name"]
            vault_db.add_split_followup(user_id, fname, amt, my_upi, merchant)
            lines.append(f"• **{fname}**: ₹{amt:.2f} ({', '.join(s['items'])})\n  Pay link generated")

        lines.append("\n*(Saved to `/followups` so you can nudge anyone who hasn't paid back.)*")
        await message_obj.reply_text("\n".join(lines), parse_mode="Markdown")

        if splits:
            first_amt = splits[0]["amount"]
            first_uri = f"upi://pay?pa={quote(my_upi)}&pn={quote('Instinct Split')}&am={first_amt:.2f}&cu=INR&tn={quote(merchant)}"
            qr_path = generate_upi_qr(first_uri, f"qr_{user_id}.png")
            with open(qr_path, "rb") as photo:
                await message_obj.reply_photo(
                    photo=photo,
                    caption=f"Scan in GPay / PhonePe / POP UPI to pay ₹{first_amt:.2f} for {merchant}",
                )
        return

    if intent in ("ticket_or_bill_calendar", "task_reminder"):
        title = parsed.get("event_title") or "Scheduled Event"
        dt_iso = parsed.get("event_date_iso") or ""
        loc = parsed.get("event_location") or ""
        notes = parsed.get("event_notes") or ""
        ics_path = create_ics_file(title, dt_iso, loc, notes, user_id)

        gcal_link = await google_workspace.create_google_calendar_event(user_id, title, dt_iso, loc, notes)
        cal_line = f"\n• **Google Calendar:** Added ([Open Event]({gcal_link}))" if gcal_link else ""

        card = (
            f"**Added to Living Trip & Calendar Card**\n"
            f"• **Event:** {title}\n"
            f"• **When:** {dt_iso}\n"
            f"• **Where:** {loc}\n"
            f"• **Details:** {notes}{cal_line}"
        )
        await message_obj.reply_text(card, parse_mode="Markdown")
        with open(ics_path, "rb") as f:
            await message_obj.reply_document(document=f, filename="instinct_event.ics", caption="Tap to import straight into Apple / Google Calendar.")
        return

    if intent == "price_arbitrage":
        items = parsed.get("items", [])
        if not items:
            await message_obj.reply_text("Tell me which items to compare across Blinkit and Zepto!")
            return
        await message_obj.reply_text(f"Running live **Blinkit vs. Zepto** price & ETA arbitrage for {len(items)} item(s)...")
        vault = vault_db.get_vault_entries(user_id, mask=False)
        browser = await _ensure_browser(user_id)
        arb = await browser.compare_blinkit_vs_zepto(items, vault)
        b = arb["stores"]["blinkit"]
        z = arb["stores"]["zepto"]
        winner = arb["winner"]

        state["draft_order"] = {"app": winner, "items": items}
        state["cart_result"] = arb["stores"][winner]
        state["cart_result"]["est_total"] = arb["stores"][winner]["total"]
        state["last_app"] = winner
        state["step"] = "AWAITING_CHECKOUT_APPROVAL"

        msg = (
            f"**Quick-Commerce Arbitrage Result**\n"
            f"• **Blinkit:** ₹{b['total']:.2f} | ETA ~{b['eta']} mins\n"
            f"• **Zepto:** ₹{z['total']:.2f} | ETA ~{z['eta']} mins\n\n"
            f"**Winner: {winner.upper()}** (cart already populated in Chrome).\n"
            "Approve to open official merchant UPI checkout?"
        )
        kb = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"Approve & Pay on {winner.title()}", callback_data="approve_checkout"),
             InlineKeyboardButton("Cancel", callback_data="cancel_flow")]
        ])
        if os.path.exists(arb["stores"][winner]["screenshot"]):
            with open(arb["stores"][winner]["screenshot"], "rb") as photo:
                await message_obj.reply_photo(photo=photo, caption=f"{winner.title()} Winning Cart")
        await message_obj.reply_text(msg, reply_markup=kb, parse_mode="Markdown")
        return

    if intent == "train_check":
        src = parsed.get("source_city") or ""
        dst = parsed.get("dest_city") or ""
        dt = parsed.get("travel_date") or parsed.get("checkin_date_iso") or ""
        if not src or not dst:
            await message_obj.reply_text("Please tell me both your **departure city** and **destination city** for trains.")
            return
        spec = parsed.get("specific_name") or parsed.get("movie_or_query") or ""
        prefs = _extract_travel_prefs(parsed, original_text)
        iso_date = _resolve_iso_date_safe(parsed.get("checkin_date_iso") or dt)

        await message_obj.reply_text(
            f"Fetching live MakeMyTrip Railways options for {src} -> {dst} ({dt or iso_date})..."
        )
        train_data = await fetch_live_trains(
            source_city=src,
            dest_city=dst,
            travel_date=dt or iso_date,
            specific_query=spec,
            max_price_inr=prefs.get("max_price_inr"),
            departure_after_hour=prefs.get("dep_after_hour"),
            avoid_upper_berth=prefs.get("avoid_upper_berth", False),
            quota=prefs.get("quota", ""),
        )
        if not await _check_live_mmt_response(message_obj, train_data, "trains"):
            return

        trains = train_data.get("trains", [])[:4]
        verified_lbl = train_data.get("verified_date_label") or train_data.get("travel_date", dt)
        state["last_train_query"] = {
            "source_city": src,
            "dest_city": dst,
            "travel_date": verified_lbl,
            "iso_date": iso_date,
            "checkout_iso": "",
            "prefs": prefs,
        }
        state["train_options"] = trains
        state["train_prefs"] = prefs
        state["train_search_data"] = train_data

        card_paths = generate_train_flashcard_images(user_id, train_data)
        await _send_media_cards(
            message_obj,
            card_paths,
            train_data,
            f"{src} -> {dst} ({verified_lbl}) — Swipe cards to compare live MMT fares & availability",
        )

        buttons = []
        for idx, tr in enumerate(trains):
            fare_tag = f" • From ₹{tr['starting_fare_inr']:,}" if tr.get("starting_fare_inr") else ""
            btn_label = f"Option #{idx + 1}: #{tr['train_number']} {tr['train_name']} ({tr['departure_time']}){fare_tag}"
            buttons.append([InlineKeyboardButton(btn_label[:62], callback_data=f"select_train_{idx}")])
        buttons.append([InlineKeyboardButton("Cancel", callback_data="cancel_flow")])

        await message_obj.reply_text(
            f"{src} -> {dst} ({verified_lbl}) — Choose Your Live MakeMyTrip Train:\n"
            "Tap an option below to lock & open MakeMyTrip Railways:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if intent == "flight_check":
        src = parsed.get("source_city") or ""
        dst = parsed.get("dest_city") or ""
        dt = parsed.get("travel_date") or parsed.get("checkin_date_iso") or ""
        if not src or not dst:
            await message_obj.reply_text("Please tell me both your **departure city** and **destination city** for flights.")
            return
        spec = parsed.get("specific_name") or parsed.get("movie_or_query") or ""
        prefs = _extract_travel_prefs(parsed, original_text)
        iso_date = _resolve_iso_date_safe(parsed.get("checkin_date_iso") or dt)

        await message_obj.reply_text(
            f"Fetching live MakeMyTrip flights for {src} -> {dst} ({dt or iso_date})..."
        )
        flight_data = await fetch_live_flights(
            source_city=src,
            dest_city=dst,
            travel_date=dt or iso_date,
            specific_query=spec,
            max_price_inr=prefs.get("max_price_inr"),
            departure_after_hour=prefs.get("dep_after_hour"),
            adults=prefs.get("adults", 1),
        )
        if not await _check_live_mmt_response(message_obj, flight_data, "flights"):
            return

        raw_options = flight_data.get("options", [])[:4]
        options = [
            {
                **o,
                "title": o["airline_and_flight"],
                "subtitle_code": o["stops_label"],
                "spec_badge": o["baggage_info"],
                "price_inr": o["price_inr"],
            }
            for o in raw_options
        ]
        verified_lbl = flight_data.get("verified_date_label") or flight_data.get("travel_date", dt)
        state["travel_options"] = options
        state["travel_category"] = "flight"
        state["travel_prefs"] = prefs
        state["last_travel_data"] = flight_data
        state["last_travel_query"] = {
            "source_city": src,
            "dest_city": dst,
            "travel_date": verified_lbl,
            "iso_date": iso_date,
            "checkout_iso": "",
            "prefs": prefs,
        }

        card_paths = generate_flight_flashcard_images(user_id, flight_data)
        await _send_media_cards(
            message_obj,
            card_paths,
            flight_data,
            f"{src} -> {dst} ({verified_lbl}) — Swipe cards to compare live MMT flights & fares",
        )

        buttons = []
        for idx, o in enumerate(options):
            btn_label = f"Option #{idx + 1}: {o['airline_and_flight']} • {o['stops_label']} • ₹{o['price_inr']:,}"
            buttons.append([InlineKeyboardButton(btn_label[:62], callback_data=f"select_travel_flight_{idx}")])
        buttons.append([InlineKeyboardButton("Cancel", callback_data="cancel_flow")])

        await message_obj.reply_text(
            f"{src} -> {dst} ({verified_lbl}) — Choose Your Live MakeMyTrip Flight:\n"
            "Tap an option below to auto-fill flight & passenger details up to Pay:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if intent == "cab_check":
        src = parsed.get("source_city") or ""
        dst = parsed.get("dest_city") or ""
        dt = parsed.get("travel_date") or parsed.get("checkin_date_iso") or ""
        if not src or not dst:
            await message_obj.reply_text("Please tell me both your **pickup location** and **drop location** for cabs.")
            return
        spec = parsed.get("specific_name") or parsed.get("movie_or_query") or ""
        prefs = _extract_travel_prefs(parsed, original_text)
        iso_date = _resolve_iso_date_safe(parsed.get("checkin_date_iso") or dt)

        await message_obj.reply_text(
            f"Fetching live MakeMyTrip cabs for {src} -> {dst} ({dt or iso_date})..."
        )
        cab_data = await fetch_live_cabs(
            source_city=src,
            dest_city=dst,
            travel_date=dt or iso_date,
            specific_query=spec,
            max_price_inr=prefs.get("max_price_inr"),
        )
        if not await _check_live_mmt_response(message_obj, cab_data, "cabs"):
            return

        raw_options = cab_data.get("options", [])[:4]
        options = [
            {
                **o,
                "title": o["provider_and_car"],
                "subtitle_code": o["car_category"],
                "spec_badge": o["inclusions"],
                "price_inr": o["price_inr"],
            }
            for o in raw_options
        ]
        verified_lbl = cab_data.get("verified_date_label") or cab_data.get("travel_date", dt)
        state["travel_options"] = options
        state["travel_category"] = "cab"
        state["travel_prefs"] = prefs
        state["last_travel_data"] = cab_data
        state["last_travel_query"] = {
            "source_city": src,
            "dest_city": dst,
            "travel_date": verified_lbl,
            "iso_date": iso_date,
            "checkout_iso": "",
            "prefs": prefs,
        }

        card_paths = generate_cab_flashcard_images(user_id, cab_data)
        await _send_media_cards(
            message_obj,
            card_paths,
            cab_data,
            f"{src} -> {dst} ({verified_lbl}) — Swipe cards to compare live MMT cabs",
        )

        buttons = []
        for idx, o in enumerate(options):
            btn_label = f"Option #{idx + 1}: {o['provider_and_car']} • ₹{o['price_inr']:,}"
            buttons.append([InlineKeyboardButton(btn_label[:62], callback_data=f"select_travel_cab_{idx}")])
        buttons.append([InlineKeyboardButton("Cancel", callback_data="cancel_flow")])

        await message_obj.reply_text(
            f"{src} -> {dst} ({verified_lbl}) — Choose Your Live MakeMyTrip Cab:\n"
            "Tap an option below to auto-fill cab booking details up to Pay:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if intent == "bus_check":
        src = parsed.get("source_city") or ""
        dst = parsed.get("dest_city") or ""
        dt = parsed.get("travel_date") or parsed.get("checkin_date_iso") or ""
        if not src or not dst:
            await message_obj.reply_text("Please tell me both your **departure city** and **destination city** for buses.")
            return
        spec = parsed.get("specific_name") or parsed.get("movie_or_query") or ""
        prefs = _extract_travel_prefs(parsed, original_text)
        iso_date = _resolve_iso_date_safe(parsed.get("checkin_date_iso") or dt)

        await message_obj.reply_text(
            f"Fetching live MakeMyTrip buses for {src} -> {dst} ({dt or iso_date})..."
        )
        bus_data = await fetch_live_buses(
            source_city=src,
            dest_city=dst,
            travel_date=dt or iso_date,
            specific_query=spec,
            max_price_inr=prefs.get("max_price_inr"),
            departure_after_hour=prefs.get("dep_after_hour"),
            avoid_upper_berth=prefs.get("avoid_upper_berth", False),
        )
        if not await _check_live_mmt_response(message_obj, bus_data, "buses"):
            return

        raw_options = bus_data.get("options", [])[:4]
        options = [
            {
                **o,
                "title": f"{o['operator_name']} ({o['departure_time']} -> {o['arrival_time']})",
                "subtitle_code": o["bus_type"],
                "spec_badge": f"₹{o['price_inr']:,}",
                "price_inr": o["price_inr"],
            }
            for o in raw_options
        ]
        verified_lbl = bus_data.get("verified_date_label") or bus_data.get("travel_date", dt)
        state["travel_options"] = options
        state["travel_category"] = "bus"
        state["travel_prefs"] = prefs
        state["last_travel_data"] = bus_data
        state["last_travel_query"] = {
            "source_city": src,
            "dest_city": dst,
            "travel_date": verified_lbl,
            "iso_date": iso_date,
            "checkout_iso": "",
            "prefs": prefs,
        }

        card_paths = generate_bus_flashcard_images(user_id, bus_data)
        await _send_media_cards(
            message_obj,
            card_paths,
            bus_data,
            f"{src} -> {dst} ({verified_lbl}) — Swipe cards to compare live MMT buses",
        )

        buttons = []
        for idx, o in enumerate(options):
            btn_label = f"Option #{idx + 1}: {o['operator_name']} ({o['departure_time']}) • ₹{o['price_inr']:,}"
            buttons.append([InlineKeyboardButton(btn_label[:62], callback_data=f"select_travel_bus_{idx}")])
        buttons.append([InlineKeyboardButton("Cancel", callback_data="cancel_flow")])

        lines = [f"{src} -> {dst} ({verified_lbl}) — Live MakeMyTrip Buses:"]
        for idx, o in enumerate(options):
            lines.append(
                f"{idx + 1}. {o['operator_name']} ({o['bus_type']})\n"
                f"   • Timing: {o['departure_time']} -> {o['arrival_time']} ({o['duration']}) | Fare: ₹{o['price_inr']:,}"
            )
        await message_obj.reply_text(
            "\n".join(lines),
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if intent == "hotel_check":
        dst = parsed.get("dest_city") or parsed.get("destination") or ""
        spec = parsed.get("specific_name") or parsed.get("movie_or_query") or ""
        if not dst and not spec:
            await message_obj.reply_text("Which **city or hotel** would you like me to search or book?")
            return

        dt = parsed.get("travel_date") or parsed.get("travel_dates") or ""
        checkin_iso = parsed.get("checkin_date_iso") or _resolve_iso_date_safe(dt)
        checkout_iso = parsed.get("checkout_date_iso") or ""
        if not checkout_iso:
            try:
                checkout_iso = (datetime.strptime(checkin_iso, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
            except ValueError:
                checkout_iso = ""

        adults = int(parsed.get("adults_count") or 2)
        children = int(parsed.get("children_count") or 0)
        rooms = int(parsed.get("rooms_count") or 1)
        target_url = parsed.get("target_site_url") or ""
        prefs = _extract_travel_prefs(parsed, original_text)
        prefs["adults"] = adults
        prefs["rooms"] = rooms

        vault = vault_db.get_vault_entries(user_id, mask=False)
        mmt_vault = vault.get("makemytrip", {})
        city_or_hotel = f"{spec}, {dst}" if spec and dst else (spec or dst)

        await message_obj.reply_text(
            f"Fetching live MakeMyTrip hotels for {city_or_hotel} ({checkin_iso} -> {checkout_iso})..."
        )
        hotel_data = await fetch_live_hotels(
            city_or_hotel=city_or_hotel,
            checkin_date=checkin_iso,
            checkout_date=checkout_iso,
            max_price_inr=prefs.get("max_price_inr"),
            rooms=rooms,
            adults=adults,
        )
        if not await _check_live_mmt_response(message_obj, hotel_data, "hotels"):
            return

        raw_options = hotel_data.get("options", [])[:4]
        options = [
            {
                **o,
                "title": o["hotel_name"],
                "subtitle_code": f"{o['star_category']} • {o['neighborhood']}",
                "spec_badge": f"₹{o['price_per_night_inr']:,}/night",
                "price_inr": o["price_per_night_inr"],
            }
            for o in raw_options
        ]
        verified_lbl = hotel_data.get("verified_date_label") or hotel_data.get("stay_dates", f"{checkin_iso} – {checkout_iso}")
        state["travel_options"] = options
        state["travel_category"] = "hotel"
        state["travel_prefs"] = prefs
        state["last_travel_data"] = hotel_data
        state["last_travel_query"] = {
            "source_city": "",
            "dest_city": dst or spec,
            "travel_date": verified_lbl,
            "checkin_date_iso": checkin_iso,
            "checkout_date_iso": checkout_iso,
            "iso_date": checkin_iso,
            "checkout_iso": checkout_iso,
            "adults_count": adults,
            "children_count": children,
            "rooms_count": rooms,
            "specific_name": spec,
            "target_site_url": target_url,
            "mmt_vault": mmt_vault,
            "prefs": prefs,
        }

        card_paths = generate_hotel_flashcard_images(user_id, hotel_data)
        await _send_media_cards(
            message_obj,
            card_paths,
            hotel_data,
            f"Hotels in {city_or_hotel} ({verified_lbl}) — Swipe cards to compare live photos & per-night tariffs",
        )

        buttons = []
        for idx, o in enumerate(options):
            btn_label = f"Option #{idx + 1}: {o['hotel_name']} • ₹{o['price_per_night_inr']:,}/night"
            buttons.append([InlineKeyboardButton(btn_label[:62], callback_data=f"select_travel_hotel_{idx}")])
        buttons.append([InlineKeyboardButton("Cancel", callback_data="cancel_flow")])

        await message_obj.reply_text(
            f"Hotels in {city_or_hotel} ({verified_lbl}) — Choose Your Live MakeMyTrip Hotel:\n"
            "Tap an option below to auto-fill room & guest details up to Pay:",
            reply_markup=InlineKeyboardMarkup(buttons),
        )
        return

    if intent == "movie_check":
        await message_obj.reply_text("Checking live availability on **BookMyShow**...", parse_mode="Markdown")
        browser = await _ensure_browser(user_id)
        res = await browser.check_seat_availability(intent, parsed)
        if os.path.exists(res["screenshot"]):
            with open(res["screenshot"], "rb") as photo:
                await message_obj.reply_photo(photo=photo, caption=res["note"])
        await message_obj.reply_text(f"Direct Booking & Payment Link: {res['url']}", disable_web_page_preview=True)
        return

    if intent == "gmail_reply_draft":
        to_addr = parsed.get("email_to") or "support@swiggy.in"
        subj = parsed.get("email_subject") or "Order Delay / Refund Escalation"
        body = parsed.get("email_body") or ""
        draft_created = await google_workspace.create_gmail_draft(user_id, to_addr, subj, body)
        mailto_url = f"https://mail.google.com/mail/?view=cm&fs=1&to={quote(to_addr)}&su={quote(subj)}&body={quote(body)}"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Open Pre-Filled Email in Gmail", url=mailto_url)]])
        status_note = "\n• **Saved directly to your Gmail Drafts folder!**" if draft_created else ""
        await message_obj.reply_text(
            f"**Gmail Reply / Escalation Draft Ready**\n• **To:** `{to_addr}`\n• **Subject:** {subj}{status_note}\n\n{body}",
            reply_markup=kb,
            parse_mode="Markdown",
        )
        return

    if intent == "gmail_or_refund":
        vault = vault_db.get_vault_entries(user_id, mask=False)
        gmail_cred = vault.get("gmail")
        if gmail_cred and gmail_cred.get("secret"):
            try:
                mail = imaplib.IMAP4_SSL("imap.gmail.com")
                mail.login(gmail_cred["identifier"], gmail_cred["secret"])
                mail.select("inbox")
                _, data = mail.search(None, "ALL")
                ids = data[0].split()[-6:]
                subjects = []
                detected_merchant = None
                for mid in reversed(ids):
                    _, msg_data = mail.fetch(mid, "(RFC822)")
                    msg_obj = email.message_from_bytes(msg_data[0][1])
                    subj = msg_obj.get("Subject", "(No Subject)")
                    frm = msg_obj.get("From", "")
                    combo = (subj + " " + frm).lower()
                    flag = ""
                    for m_name in ("swiggy", "zomato", "amazon"):
                        if m_name in combo and any(k in combo for k in ("refund", "delay", "late", "cancel", "issue")):
                            detected_merchant = m_name
                            flag = f" **[Refund/Delay Alert — {m_name.title()}]**"
                    subjects.append(f"• {subj} — _{frm}_{flag}")
                mail.logout()
                kb = None
                if detected_merchant:
                    kb = InlineKeyboardMarkup([[
                        InlineKeyboardButton(f"Open {detected_merchant.title()} Support Chat in Chrome", callback_data=f"refund_chat_{detected_merchant}")
                    ]])
                await message_obj.reply_text(
                    "**Latest Gmail Summary & Refund Autopilot Scan:**\n" + "\n".join(subjects),
                    reply_markup=kb,
                    parse_mode="Markdown",
                )
            except Exception:
                browser = await _ensure_browser(user_id)
                await browser.start()
                await browser.page.goto("https://mail.google.com", wait_until="domcontentloaded")
                await message_obj.reply_text("Opened Gmail in your persistent Chrome window.", parse_mode="Markdown")
        else:
            link = vault_db.generate_vault_link(user_id)
            await message_obj.reply_text(f"Add your Gmail + App Password in your Vault to enable inbox scan:\n{link}")
        return

    state["draft_order"] = parsed
    state["last_app"] = parsed.get("app", state["last_app"])
    state["step"] = "CONFIRMING_LIST"

    lines = [
        f"{idx}. **{i['name']}** — `{i['quantity']}`" + (" *(please verify)*" if i.get("is_unclear") else "")
        for idx, i in enumerate(parsed.get("items", []), start=1)
    ]
    msg = (
        f"**Extracted Grocery List ({state['last_app'].title()})**\n"
        + ("\n".join(lines) or "No items detected.")
        + "\n\nDo you approve adding these items to your cart?"
    )
    if parsed.get("clarification_needed"):
        msg += f"\n*(Note: {parsed['clarification_needed']})*"

    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("Approve & Add to Cart", callback_data="confirm_list"),
         InlineKeyboardButton("Cancel", callback_data="cancel_flow")]
    ])
    await message_obj.reply_text(msg, reply_markup=kb, parse_mode="Markdown")


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    state = get_state(user_id)

    await update.message.reply_text("Reading image with Gemini Vision...")
    photo_file = await update.message.photo[-1].get_file()
    img_bytes = await photo_file.download_as_bytearray()
    caption = update.message.caption or ""

    parsed = ai_parser.analyze_photo(bytes(img_bytes), caption, default_app=state["last_app"])
    await route_parsed_intent(update.message, user_id, parsed, original_text=caption)


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.message or update.edited_message
    if not msg or not msg.text:
        return
    user_id = update.effective_user.id
    text = msg.text.strip()
    state = get_state(user_id)

    _record_chat(user_id, "user", text)

    if state["step"] == "TRIP_CLARIFYING":
        await _run_interactive_trip_planner(msg, user_id, text)
        return

    m_otp = re.search(r"\b(\d{4,6})\b", text)
    if m_otp and (
        state.get("step") == "WAITING_UNIVERSAL_OTP"
        or any(k in text.lower() for k in ("otp", "code", "amazon", "nike", "flipkart"))
    ):
        otp_digits = m_otp.group(1)
        pending = state.get("pending_universal") or {}
        site_name = pending.get("site_name", "the site")
        try:
            await msg.delete()
        except Exception:
            pass

        status_msg = await update.effective_chat.send_message(
            f"Submitting OTP on {site_name.title()} and resuming your task..."
        )
        browser = await _ensure_browser(user_id)
        await browser.submit_otp(otp_digits)
        await asyncio.sleep(2.5)

        state["step"] = "IDLE"
        state["pending_universal"] = None
        profile = vault_db.get_traveler_profile(user_id)
        resume_goal = pending.get("goal") or "Finish signing in, add the requested item to cart, and stop at checkout."
        res = await browser.universal_buy_and_checkout(
            site_name=site_name,
            site_url="",
            task_instruction=resume_goal,
            profile=profile,
            max_steps=20,
        )
        _record_chat(user_id, "assistant", f"Submitted OTP on {site_name} and resumed task ({res['status']}).")
        await send_universal_checkout_handoff(status_msg, user_id, site_name, res)
        return

    if state["step"] == "WAITING_TRAVELER_PROFILE" and "|" in text:
        parts = [p.strip() for p in text.split("|")]
        full_name = parts[0] if len(parts) > 0 else ""
        phone = parts[1] if len(parts) > 1 else ""
        email_addr = parts[2] if len(parts) > 2 else ""
        age = parts[3] if len(parts) > 3 else "28"
        gender = parts[4] if len(parts) > 4 else "Male"
        vault_db.save_vault_entry(
            user_id,
            "traveler_profile",
            identifier=full_name,
            secret=phone,
            upi_id=email_addr,
            address=f"{full_name} | {age} | {gender}",
        )
        try:
            await msg.delete()
        except Exception:
            pass
        job = state.get("pending_autofill_job") or {}
        state["step"] = "IDLE"
        status_msg = await update.effective_chat.send_message(
            f"Saved Traveler Profile (**{full_name}**) to Encrypted Vault. Checking website sign-ins & resuming auto-fill...",
            parse_mode="Markdown",
        )
        if job.get("tid"):
            await _run_batch_with_auth_gate(status_msg, user_id, job["tid"])
        return

    if state["step"] == "WAITING_SITE_CREDENTIALS":
        auth_meta = state.get("pending_site_auth") or {}
        job = state.get("pending_autofill_job") or {}
        site_key = auth_meta.get("site_key", "travel_site")
        site_label = auth_meta.get("site_label", "Website")
        entry_url = auth_meta.get("entry_url", "")

        try:
            await msg.delete()
        except Exception:
            pass

        if text.lower() == "skip":
            state.setdefault("skipped_sites", set()).add(site_key)
            status_msg = await update.effective_chat.send_message(
                f"Continuing as guest on **{site_label}**...", parse_mode="Markdown"
            )
        else:
            parts = [p.strip() for p in text.split("|", 1)]
            ident = parts[0]
            sec = parts[1] if len(parts) > 1 else ""
            vault_db.save_vault_entry(user_id, site_key, identifier=ident, secret=sec)
            status_msg = await update.effective_chat.send_message(
                f"Credentials encrypted in Vault. Signing into **{site_label}**...",
                parse_mode="Markdown",
            )
            browser = await _ensure_browser(user_id)
            auth_res = await browser.verify_or_login_site(
                site_label, entry_url, {"identifier": ident, "secret": sec}
            )
            if auth_res.get("status") == "OTP_REQUIRED":
                state["step"] = "WAITING_SITE_OTP"
                await status_msg.reply_text(
                    f"Enter the **OTP** sent by **{site_label}** (auto-deleted):",
                    parse_mode="Markdown",
                )
                return
            if auth_res.get("status") == "CAPTCHA_REQUIRED":
                tab_idx = len(browser.context.pages) - 1 if getattr(browser, "context", None) and browser.context.pages else 0
                live_url = create_live_session_link(user_id, tab_idx=tab_idx)
                state["step"] = "IDLE"
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("Open Live Browser to Solve CAPTCHA ↗", url=live_url)],
                    [InlineKeyboardButton("✓ Done — Resume Auto-Fill", callback_data=f"autofill_all_{job.get('tid', '')}")],
                ])
                await status_msg.reply_text(
                    f"**{site_label} CAPTCHA Required**\n"
                    f"Open the Live Browser link below, solve the CAPTCHA & sign in, then tap **Done — Resume Auto-Fill**:\n{live_url}",
                    parse_mode="Markdown",
                    reply_markup=kb,
                )
                return

        state["step"] = "IDLE"
        state["pending_site_auth"] = None
        if job.get("tid"):
            await _run_batch_with_auth_gate(status_msg, user_id, job["tid"])
        return

    if state["step"] == "WAITING_SITE_OTP":
        m_site_otp = re.search(r"\b(\d{4,6})\b", text)
        if m_site_otp:
            auth_meta = state.get("pending_site_auth") or {}
            job = state.get("pending_autofill_job") or {}
            site_label = auth_meta.get("site_label", "Website")
            try:
                await msg.delete()
            except Exception:
                pass
            status_msg = await update.effective_chat.send_message(
                f"Submitting OTP on **{site_label}** and resuming auto-fill...",
                parse_mode="Markdown",
            )
            browser = await _ensure_browser(user_id)
            await browser.submit_otp(m_site_otp.group(1), "")
            state["step"] = "IDLE"
            state["pending_site_auth"] = None
            if job.get("tid"):
                await _run_batch_with_auth_gate(status_msg, user_id, job["tid"])
            return

    if state["step"] == "WAITING_OTP":
        m_g_otp = re.search(r"\b(\d{4,6})\b", text)
        if m_g_otp:
            try:
                await msg.delete()
            except Exception:
                pass
            await update.effective_chat.send_message("Verifying OTP...")
            app_name = state["draft_order"]["app"]
            vault_entry = vault_db.get_vault_entries(user_id, mask=False).get(app_name, {})
            browser = await _ensure_browser(user_id)
            await browser.submit_otp(m_g_otp.group(1), vault_entry.get("address", ""))
            await proceed_to_cart(update.effective_chat, user_id)
            return

    if state["step"] == "WAITING_MMT_OTP":
        m_m_otp = re.search(r"\b(\d{4,6})\b", text)
        if m_m_otp:
            try:
                await msg.delete()
            except Exception:
                pass
            status_msg = await update.effective_chat.send_message("Verifying MakeMyTrip OTP and auto-filling your booking details...")
            browser = await _ensure_browser(user_id)
            q_info = state.get("last_travel_query") or {}
            res = await browser.complete_mmt_otp_and_search(m_m_otp.group(1), q_info)
            await _send_hotel_browser_result(status_msg, user_id, res)
            return

    if state["step"] == "WAITING_LOGIN_OTP":
        m_l_otp = re.search(r"\b(\d{4,6})\b", text)
        if m_l_otp:
            try:
                await msg.delete()
            except Exception:
                pass
            app_name = state.get("last_app", "makemytrip")
            await update.effective_chat.send_message(f"Submitting {app_name.title()} OTP...")
            browser = await _ensure_browser(user_id)
            await browser.submit_otp(m_l_otp.group(1), "")
            shot = f"login_{user_id}.png"
            await browser.page.screenshot(path=shot, full_page=False)
            state["step"] = "IDLE"
            if os.path.exists(shot):
                with open(shot, "rb") as photo:
                    await update.effective_chat.send_photo(
                        photo=photo,
                        caption=f"Signed into {app_name.title()}! Your session is now saved in Chrome.",
                    )
            return

    if state["step"] == "WAITING_UPI_ID" and "@" in text and " " not in text:
        upi_clean = text.strip().lower()
        vault_db.save_vault_entry(user_id, "upi", identifier="personal_upi", upi_id=upi_clean)
        try:
            await msg.delete()
        except Exception:
            pass
        order = state.get("draft_order") or {"app": state["last_app"], "items": []}
        cart = state.get("cart_result") or {"added": order.get("items", []), "est_total": 0.0}
        status_msg = await update.effective_chat.send_message(
            f"UPI ID encrypted in Vault (chat message auto-deleted). Opening {order['app'].title()}'s official UPI payment options..."
        )
        await send_universal_checkout_handoff(status_msg, user_id, order["app"], cart)
        return

    if not vault_db.get_vault_entries(user_id) and state["step"] == "IDLE":
        await send_welcome_and_vault(update, user_id)
        return

    await msg.reply_text("Understanding your request...")
    recent_turns = "\n".join(f"{h['role'].upper()}: {h['text']}" for h in state.get("history", [])[-20:])
    pending_ctx = state.get("pending_order_context", "")
    contextual_text = (
        f"Recent conversation history:\n{recent_turns}\n\n"
        f"Active pending order: {pending_ctx or 'None'}\n\n"
        f"Current user message:\n{text}"
    )
    parsed = ai_parser.analyze_text(contextual_text, default_app=state["last_app"])
    await route_parsed_intent(msg, user_id, parsed, original_text=text)


async def _open_grocery_payment_handoff(message_obj, user_id: int):
    state = get_state(user_id)
    order = state.get("draft_order") or {"app": state.get("last_app", "blinkit"), "items": []}
    app_name = order["app"]
    cart = state.get("cart_result") or {"added": [], "est_total": 0.0}
    vault = vault_db.get_vault_entries(user_id, mask=False)
    user_upi = next((v.get("upi_id") for v in vault.values() if v.get("upi_id")), "")

    if not user_upi:
        state["step"] = "WAITING_UPI_ID"
        vault_link = vault_db.generate_vault_link(user_id)
        await message_obj.reply_text(
            "I don't have your **UPI ID** yet.\n\n"
            "Reply with your UPI ID (e.g. `name@okicici`) — I'll encrypt it in your Vault and auto-delete your message — "
            f"or add it in your Vault:\n{vault_link}",
            parse_mode="Markdown",
        )
        return

    browser = await _ensure_browser(user_id)
    await browser.start()
    pay_res = await browser.open_merchant_upi_checkout(
        user_upi_id=user_upi,
        fallback_amount=float(cart.get("est_total") or 0.0),
    )

    amt_label = pay_res.get("detected_amount") or (
        f"₹{cart.get('est_total', 0):.2f}".rstrip("0").rstrip(".") if cart.get("est_total", 0) > 0 else "See Checkout Total"
    )
    num_amt = pay_res.get("numeric_amount") or (f"{cart['est_total']:.2f}" if cart.get("est_total", 0) > 0 else "")
    upi_uri = pay_res.get("upi_uri", "")

    if not upi_uri and num_amt:
        upi_uri = f"upi://pay?pa={quote(user_upi)}&pn={quote(app_name.title())}&am={num_amt}&cu=INR&tn={quote(f'{app_name.title()} Grocery Order')}"

    pay_res["screenshot"] = pay_res.get("payment_screenshot", "")
    pay_res["upi_uri"] = _ensure_amount_in_upi_uri(upi_uri, num_amt)
    pay_res["detected_amount"] = amt_label
    pay_res["numeric_amount"] = num_amt

    state["step"] = "IDLE"
    await send_universal_checkout_handoff(message_obj, user_id, app_name, pay_res)


async def proceed_to_cart(target_obj, user_id: int):
    state = get_state(user_id)
    order = state["draft_order"]
    app_name = order["app"]
    vault_entry = vault_db.get_vault_entries(user_id, mask=False).get(app_name, {})
    browser = await _ensure_browser(user_id)

    send_text = target_obj.reply_text if hasattr(target_obj, "reply_text") else target_obj.send_message
    send_photo = target_obj.reply_photo if hasattr(target_obj, "reply_photo") else target_obj.send_photo

    await send_text(f"Adding {len(order['items'])} item(s) to your **{app_name.title()}** cart...", parse_mode="Markdown")
    cart_res = await browser.build_cart(app_name, order["items"], vault_entry.get("address", ""))
    state["cart_result"] = cart_res
    state["step"] = "AWAITING_FINAL_GROCERY_CONFIRM"

    added_str = "\n".join(f"  ✓ {x}" for x in cart_res["added"]) or "  None"
    missing_str = "\n".join(f"  ✗ {x}" for x in cart_res["missing"]) or "  None"
    tot_str = f"₹{cart_res['est_total']:.2f}".rstrip("0").rstrip(".") if cart_res.get("est_total", 0) > 0 else "See cart screenshot"

    summary = (
        f"**Cart Ready on {app_name.title()}**\n"
        f"**Added ({len(cart_res['added'])}):**\n{added_str}\n"
        f"**Missing ({len(cart_res['missing'])}):**\n{missing_str}\n"
        f"**Cart Total:** {tot_str}\n\n"
        "One final check — do you want to **add anything more**, or **proceed to pay**?"
    )
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("Proceed to Pay", callback_data="approve_checkout")],
        [InlineKeyboardButton("Add More Items", callback_data="add_more_items"),
         InlineKeyboardButton("Cancel", callback_data="cancel_flow")],
    ])

    if os.path.exists(cart_res["cart_screenshot"]):
        with open(cart_res["cart_screenshot"], "rb") as photo:
            await send_photo(photo=photo, caption=f"{app_name.title()} Cart — verify items & total.")
    await send_text(summary, reply_markup=kb, parse_mode="Markdown")


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    try:
        await query.answer()
    except Exception:
        pass
    user_id = query.from_user.id
    state = get_state(user_id)

    if query.data == "cancel_flow":
        state["step"] = "IDLE"
        state["trip_context"] = ""
        PENDING_TRIP_SLOTS.pop(user_id, None)
        await query.edit_message_text("Cancelled. No actions taken and no money spent.")
        return

    if query.data.startswith("stop_alert_"):
        alert_id = int(query.data.split("stop_alert_", 1)[1])
        ok = price_monitor.delete_price_alert(user_id, alert_id)
        if ok:
            await query.edit_message_text(f"✓ Stopped Price Alert **#{alert_id}**.", parse_mode="Markdown")
        else:
            await query.edit_message_text(f"Alert #{alert_id} was already stopped.")
        return

    if query.data.startswith("autofill_all_"):
        tid = query.data.split("autofill_all_", 1)[1]
        await query.edit_message_text(
            "⚡ **Starting Smart Auto-Fill Workflow**\n"
            "1. Verifying Vault Traveler Profile\n"
            "2. Checking sign-in status on every booking site\n"
            "3. Filling routes, rooms & passenger details up to Pay...",
            parse_mode="Markdown",
        )
        await _run_batch_with_auth_gate(query.message, user_id, tid)
        return

    if query.data == "add_more_items":
        state["step"] = "IDLE"
        await query.edit_message_text(
            f"Sure! Send the extra grocery items (text or photo) and I'll add them to your open **{state['last_app'].title()}** cart.",
            parse_mode="Markdown",
        )
        return

    if query.data == "approve_checkout":
        await query.edit_message_text(
            f"Opening **{state['last_app'].title()}** UPI payment with your Vault UPI ID...",
            parse_mode="Markdown",
        )
        await _open_grocery_payment_handoff(query.message, user_id)
        return

    if query.data.startswith("autofill_trip_"):
        parts = query.data.split("_", 3)
        tid = parts[2]
        oid = parts[3]
        session = vault_db.get_trip_proposal(tid)
        if not session:
            await query.message.reply_text("Trip session expired. Please generate a new itinerary.")
            return
        proposal = session["proposal"]
        option = next((o for o in proposal.get("options", []) if o["id"] == oid), None)
        if not option:
            await query.message.reply_text("Option not found in trip session.")
            return

        await query.message.reply_text(
            f"⚡ **Auto-Filling {option['title']}** in Chrome using your Vault Traveler Profile — stopping right at the Pay button...",
            parse_mode="Markdown",
        )
        await _execute_trip_segment_autofill(query.message, user_id, proposal, option)
        return

    if query.data.startswith("select_train_"):
        idx = int(query.data.split("_")[-1])
        trains = state.get("train_options", [])
        if idx >= len(trains):
            await query.edit_message_text("Please search trains again to refresh options.")
            return
        chosen = trains[idx]
        vault_db.save_selected_train(user_id, chosen)

        q_info = dict(state.get("last_train_query") or {})
        prefs = dict(q_info.get("prefs") or state.get("train_prefs") or {})
        origin = q_info.get("source_city") or chosen.get("from_station", "")
        dest = q_info.get("dest_city") or chosen.get("to_station", "")
        iso_date = q_info.get("iso_date") or _resolve_iso_date_safe(q_info.get("travel_date", ""))

        await query.edit_message_text(
            f"Option #{idx + 1} Selected: #{chosen.get('train_number', '')} — {chosen.get('train_name', '')}\n"
            f"• Timing: {chosen.get('departure_time', '')} ({chosen.get('from_station', '')}) -> "
            f"{chosen.get('arrival_time', '')} ({chosen.get('to_station', '')})\n\n"
            "Auto-filling route, train & passenger details on MakeMyTrip Railways..."
        )
        await _book_selected_option_with_mmt(
            message_obj=query.message,
            user_id=user_id,
            vertical="trains",
            origin=origin,
            dest=dest,
            iso_date=iso_date,
            checkout_iso="",
            chosen_opt=chosen,
            prefs=prefs,
            display_title=f"#{chosen.get('train_number', '')} {chosen.get('train_name', '')}".strip(),
        )
        return

    if query.data.startswith("select_travel_"):
        parts = query.data.split("_")
        cat = parts[2]
        idx = int(parts[3])
        options = state.get("travel_options", [])
        if idx >= len(options):
            await query.edit_message_text(f"Please search {cat}s again to refresh options.")
            return
        chosen = options[idx]

        vertical_map = {
            "flight": "flights",
            "flights": "flights",
            "hotel": "hotels",
            "hotels": "hotels",
            "bus": "buses",
            "buses": "buses",
            "cab": "cabs",
            "cabs": "cabs",
        }
        vertical = vertical_map.get(cat, cat)

        q_info = dict(state.get("last_travel_query") or {})
        prefs = dict(q_info.get("prefs") or state.get("travel_prefs") or {})
        origin = "" if vertical == "hotels" else q_info.get("source_city", "")
        dest = q_info.get("dest_city", "") or chosen.get("hotel_name", "")
        iso_date = (
            q_info.get("iso_date")
            or q_info.get("checkin_date_iso")
            or _resolve_iso_date_safe(q_info.get("travel_date", ""))
        )
        checkout_iso = q_info.get("checkout_iso") or q_info.get("checkout_date_iso") or ""

        title = (
            chosen.get("title")
            or chosen.get("hotel_name")
            or chosen.get("airline_and_flight")
            or chosen.get("operator_name")
            or chosen.get("provider_and_car")
            or cat.title()
        )
        price_val = chosen.get("price_inr") or chosen.get("price_per_night_inr") or 0
        price_str = f" • ₹{price_val:,}" if price_val else ""

        q_info["selected_option"] = chosen
        state["last_travel_query"] = q_info

        await query.edit_message_text(
            f"Option #{idx + 1} Selected ({cat.title()}): {title}{price_str}\n"
            f"• Details: {chosen.get('subtitle_code', '')} | {chosen.get('spec_badge', '')}\n\n"
            "Auto-filling booking & passenger details on MakeMyTrip up to the Pay button..."
        )
        await _book_selected_option_with_mmt(
            message_obj=query.message,
            user_id=user_id,
            vertical=vertical,
            origin=origin,
            dest=dest,
            iso_date=iso_date,
            checkout_iso=checkout_iso,
            chosen_opt=chosen,
            prefs=prefs,
            display_title=title,
        )
        return

    if query.data.startswith("refund_chat_"):
        merchant = query.data.split("_")[-1]
        browser = await _ensure_browser(user_id)
        url = await browser.open_refund_support_chat(merchant)
        await query.message.reply_text(
            f"**Refund Autopilot:** Opened **{merchant.title()}** support/orders page in Chrome:\n{url}",
            parse_mode="Markdown",
        )
        return

    if query.data == "confirm_list":
        order = state["draft_order"]
        app_name = order["app"]
        vault = vault_db.get_vault_entries(user_id, mask=False)

        if app_name not in vault or not vault[app_name].get("address"):
            link = vault_db.generate_vault_link(user_id)
            await query.edit_message_text(
                f"Please save your {app_name.title()} phone number and delivery address in your Vault first:\n{link}"
            )
            return

        await query.edit_message_text(f"Opening {app_name.title()} and checking sign-in session...")
        browser = await _ensure_browser(user_id)

        status = await browser.ensure_logged_in(app_name, vault[app_name])
        if status == "OTP_REQUIRED":
            state["step"] = "WAITING_OTP"
            await query.message.reply_text(f"Enter the OTP sent by {app_name.title()} to your phone:")
        else:
            await proceed_to_cart(query.message, user_id)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    logging.error("Exception while handling an update:", exc_info=context.error)
    err_msg = str(context.error)[:180]
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                f"Temporary issue: {err_msg}\nPlease try again."
            )
        except Exception:
            pass


async def cmd_invite(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    bot_username = context.bot.username
    code, total_count, msg = vault_db.create_invite_code(user_id)

    invites = vault_db.get_user_invites(user_id)
    joined_count = sum(1 for i in invites if i["invited_user_id"] is not None)
    remaining = max(0, vault_db.MAX_INVITES_PER_USER - len(invites))

    if not code:
        await update.message.reply_text(
            f"🚫 **{msg}**\n\n"
            f"• Links created: **{len(invites)}/{vault_db.MAX_INVITES_PER_USER}**\n"
            f"• Friends joined: **{joined_count}**",
            parse_mode="Markdown",
        )
        return

    invite_url = f"https://t.me/{bot_username}?start={code}"
    share_text = "Check out this AI assistant bot! Join using my exclusive invite link:"
    share_url = f"https://t.me/share/url?url={quote(invite_url)}&text={quote(share_text)}"

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📤 Share Invite Link", url=share_url)],
    ])

    await update.message.reply_text(
        f"🎟 **Your Invite Link ({total_count}/{vault_db.MAX_INVITES_PER_USER})**\n\n"
        f"`{invite_url}`\n\n"
        f"• One-time use only\n"
        f"• Remaining invites you can create: **{remaining}**\n"
        f"• Friends who joined so far: **{joined_count}**",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )


async def _on_startup(application):
    price_monitor.init_price_alerts_db()
    asyncio.create_task(price_monitor.start_price_monitor_loop())


if __name__ == "__main__":
    vault_db.init_db()
    app = (
        ApplicationBuilder()
        .token(os.getenv("TELEGRAM_BOT_TOKEN"))
        .connect_timeout(30.0)
        .read_timeout(40.0)
        .write_timeout(40.0)
        .pool_timeout(40.0)
        .post_init(_on_startup)
        .build()
    )
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("vault", vault_cmd))
    app.add_handler(CommandHandler("alerts", alerts_cmd))
    app.add_handler(CommandHandler("sync", sync_cmd))
    app.add_handler(CommandHandler("wipe", wipe_cmd))
    app.add_handler(CommandHandler("followups", followups_cmd))
    app.add_handler(CommandHandler("invite", cmd_invite))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_error_handler(error_handler)
    print("Instinct AI Full Bot running with Price Monitor & Google Workspace Sync...")
    app.run_polling(bootstrap_retries=-1)