import os
import json
import time
from datetime import datetime
from urllib.parse import quote
from dotenv import load_dotenv
from google import genai
from google.genai import types, errors
from openai import OpenAI

load_dotenv()

client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))

MODELS = [
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.6-flash",
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
]

_or_client = None
if os.getenv("OPENROUTER_API_KEY"):
    _or_client = OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=os.getenv("OPENROUTER_API_KEY"),
    )

INKLING_MODEL = "thinkingmachines/inkling-2-mini"
USE_INKLING = os.getenv("USE_INKLING_FOR_INTENT", "false").lower() == "true"


def call_inkling(system_prompt: str, user_text: str, temperature: float = 0.2) -> str:
    if not _or_client:
        raise RuntimeError("OPENROUTER_API_KEY is not set in .env")
    resp = _or_client.chat.completions.create(
        model=INKLING_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ],
        temperature=temperature,
    )
    return (resp.choices[0].message.content or "").strip()


def _generate_with_fallback(contents, config=None):
    last_err = None
    for round_idx in range(2):
        for model_name in MODELS:
            try:
                return client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config=config,
                )
            except errors.ServerError as e:
                last_err = e
                time.sleep(1.0 * (round_idx + 1))
            except errors.ClientError as e:
                last_err = e
                if getattr(e, "code", None) in (404, 429):
                    time.sleep(0.5)
                    continue
                raise
        time.sleep(2.5)
    raise last_err


def _clean_json(raw_text: str) -> dict:
    txt = (raw_text or "").strip()
    if txt.startswith("```"):
        txt = txt.split("\n", 1)[-1]
        if txt.endswith("```"):
            txt = txt.rsplit("```", 1)[0]
    start = txt.find("{")
    end = txt.rfind("}")
    if start != -1 and end != -1 and end > start:
        txt = txt[start : end + 1]
    return json.loads(txt.strip())


def _today_context() -> str:
    now = datetime.now()
    return f"Today's date is {now.strftime('%A, %B %d, %Y')}."


def generate_interactive_trip_proposal(user_prompt: str) -> dict:
    """
    Single-roof MakeMyTrip Travel Architect:
    - Seasonal, weather-aware, safety-aware & budget-aware itinerary.
    - Returns top 3–4 curated options per category with ratings, reviews, photo queries & lat/lng.
    - Populates booking_platform as 'MakeMyTrip' across flights, hotels, trains, buses, cabs & packages.
    """
    system_instruction = f"""
{_today_context()}
You are Instinct AI's Senior Travel Architect, Seasonal Weather Analyst & Local Safety Advisor.
All travel bookings (Flights, Hotels, Trains, Buses, Cabs, Holiday Packages) happen under ONE roof: **MakeMyTrip**.

1. SEASONAL, WEATHER & EXCLUSION INTELLIGENCE:
   - Determine the travel month/season from the user's prompt.
   - Populate "seasonal_analysis" with travel_month_season, weather_assessment, excluded_places, and alternate_routes.

2. SAFETY & SPECIAL CONSTRAINTS:
   - Recommend well-lit, central, verified safe neighborhoods and include safety tips.

3. STRICT BUDGET ADHERENCE:
   - Ensure the SUM of cheapest outbound + hotel (full stay) + local_cab + return fits COMFORTABLY UNDER any stated budget.

4. ULTRA-DETAILED DAY-BY-DAY PLAN (NO SKIPPED DAYS):
   - Output EVERY consecutive day in "daily_itinerary": day_num 1..N.
   - Every day MUST include 4 time-boxed activities: Morning, Afternoon, Evening, and Dinner/Stay Note with exact place names, transport mode, INR cost, and safety tip.

5. COMPLETE TRANSPORT & HOTELS (TOP 3–4 PER CATEGORY):
   - Provide **3 outbound options**, **3 return options**, **3 local_cab options**, and **4 distinct hotel options**.
   - Set "booking_platform": "MakeMyTrip" for all options.
   - Every hotel MUST include: "rating", "review_count", "review_snippet", "photo_query", "lat", and "lng".

6. INTERACTIVE MAP ATTRACTIONS ("attractions_map"):
   - Include 8-12 safe sightseeing spots with accurate decimal "lat" and "lng", "name", "day_num", and "category".

Return ONLY valid JSON matching the schema:
{{
  "needs_clarification": false,
  "clarifying_question": "",
  "trip_title": "string",
  "origin": "string",
  "destination": "string",
  "travel_dates": "string",
  "companions": "string",
  "overview_paragraph": "string",
  "seasonal_analysis": {{
    "travel_month_season": "string",
    "weather_assessment": "string",
    "excluded_places": [
      {{"place": "string", "reason": "string", "recommended_instead": "string"}}
    ],
    "alternate_routes": [
      {{"primary_route": "string", "risk_trigger": "string", "alternate_route": "string"}}
    ]
  }},
  "attractions_map": [
    {{"name": "string", "lat": 31.1048, "lng": 77.1734, "day_num": 1, "category": "string"}}
  ],
  "options": [
    {{
      "id": "string",
      "category": "outbound | hotel | local_cab | return",
      "transport_mode": "flight | train | bus | car | stay",
      "title": "string",
      "subtitle": "string",
      "price_label": "string",
      "numeric_price": 0,
      "highlights": ["string"],
      "policy": "string",
      "booking_platform": "MakeMyTrip",
      "search_query": "string",
      "booking_url": "string",
      "rating": 4.5,
      "review_count": 850,
      "review_snippet": "string",
      "photo_query": "string",
      "lat": 31.1048,
      "lng": 77.1734
    }}
  ],
  "daily_itinerary": [
    {{
      "day_num": 1,
      "theme": "string",
      "activities": [
        {{"time": "Morning", "activity": "string"}}
      ]
    }}
  ],
  "weather_summary": [
    {{"place": "string", "temp": "string", "advice": "string"}}
  ]
}}
"""
    try:
        response = _generate_with_fallback(
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                tools=[types.Tool(google_search=types.GoogleSearch())],
                response_mime_type="application/json",
                temperature=0.35,
            ),
        )
        data = _clean_json(response.text)
    except Exception:
        response = _generate_with_fallback(
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_instruction,
                response_mime_type="application/json",
                temperature=0.35,
            ),
        )
        data = _clean_json(response.text)

    origin = data.get("origin", "")
    dest = data.get("destination", "")
    dates = data.get("travel_dates", "")
    mode_map = {
        "flight": "https://www.makemytrip.com/flights/",
        "train": "https://www.makemytrip.com/railways/",
        "bus": "https://www.makemytrip.com/bus-tickets/",
        "car": "https://www.makemytrip.com/cabs/",
        "cab": "https://www.makemytrip.com/cabs/",
        "stay": "https://www.makemytrip.com/hotels/",
        "hotel": "https://www.makemytrip.com/hotels/",
    }
    for idx, opt in enumerate(data.get("options", []), start=1):
        opt["booking_platform"] = "MakeMyTrip"
        if not opt.get("id"):
            opt["id"] = f"opt_{idx}"
        if not opt.get("search_query"):
            route = (
                f"{origin} to {dest}"
                if opt.get("category") == "outbound"
                else (f"{dest} to {origin}" if opt.get("category") == "return" else dest)
            )
            opt["search_query"] = f"MakeMyTrip {opt.get('title', '')} {route} {dates}".strip()
        raw_burl = str(opt.get("booking_url") or "")
        if not raw_burl.startswith("https://www.makemytrip.com"):
            tmode = (opt.get("transport_mode") or "").lower().strip()
            opt["booking_url"] = mode_map.get(tmode, "https://www.makemytrip.com/")
        if opt.get("category") == "hotel" and not opt.get("photo_query"):
            opt["photo_query"] = f"{opt.get('title', '')} {dest} hotel exterior"

    itinerary = data.get("daily_itinerary") or []
    for idx, day in enumerate(itinerary, start=1):
        day["day_num"] = idx

    return data


def _intent_system_prompt(default_app: str) -> str:
    return f"""
{_today_context()}
You are Instinct AI's intelligent multimodal intent & memory parser.
Default quick-commerce grocery app is '{default_app}'.
All travel searches (Flights, Hotels, Trains, Buses, Cabs, Holiday Packages) route through **MakeMyTrip**.

Classify the user's request into ONE of these exact intents:
- "recommendation_chat"
- "trip_planner"
- "flight_check"
- "train_check"
- "bus_check"
- "cab_check"
- "hotel_check"
- "holiday_package_check"
- "price_alert_create"
- "travel_doc_checklist"
- "workspace_sync"
- "movie_check"
- "universal_web_action"
- "account_login"
- "price_arbitrage"
- "grocery_order"
- "bill_split"
- "ticket_or_bill_calendar"
- "task_reminder"
- "gmail_or_refund"
- "gmail_reply_draft"

Return ONLY valid JSON:
{{
  "intent": "string",
  "app": "{default_app}",
  "reply_text": "",
  "items": [{{"name": "string", "quantity": "1", "is_unclear": false}}],
  "clarification_needed": "",
  "origin": "",
  "destination": "",
  "source_city": "",
  "dest_city": "",
  "travel_date": "",
  "travel_dates": "",
  "checkin_date_iso": "",
  "checkout_date_iso": "",
  "adults_count": 2,
  "children_count": 0,
  "rooms_count": 1,
  "budget": "",
  "target_price_inr": 0,
  "vertical": "",
  "doc_type": "",
  "companions": "",
  "specific_name": "",
  "movie_or_query": "",
  "is_direct_booking": false,
  "target_site_name": "MakeMyTrip",
  "target_site_url": "https://www.makemytrip.com",
  "task_instruction": "",
  "merchant_name": "",
  "total_amount": 0.0,
  "splits": [{{"name": "string", "amount": 0.0, "items": ["string"]}}],
  "event_title": "",
  "event_date_iso": "",
  "event_location": "",
  "event_notes": "",
  "email_to": "",
  "email_subject": "",
  "email_body": ""
}}
"""


def analyze_text(text: str, default_app: str = "blinkit") -> dict:
    sys_prompt = _intent_system_prompt(default_app)

    if USE_INKLING and _or_client:
        try:
            raw = call_inkling(sys_prompt, text, temperature=0.1)
            return _clean_json(raw)
        except Exception as e:
            print(f"[Inkling intent fallback -> Gemini]: {e}")

    response = _generate_with_fallback(
        contents=text,
        config=types.GenerateContentConfig(
            system_instruction=sys_prompt,
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )
    return _clean_json(response.text)


def answer_recommendation_chat(user_message: str, history: list[dict], last_recs: str = "") -> str:
    formatted_history = "\n".join(
        f"{h['role'].upper()}: {h['text']}" for h in history[-20:]
    )
    prompt = (
        f"{_today_context()}\n"
        "You are Instinct AI, a sharp, adaptive personal travel & lifestyle assistant on Telegram.\n"
        "Read the full conversation history so you link follow-ups accurately.\n\n"
        "HOW TO RESPOND:\n"
        "1. Understand the user's real goal and give 3–4 specific, numbered options with approximate INR prices.\n"
        "2. For travel requests, offer to lock and pre-fill the selected option on **MakeMyTrip**.\n"
        "3. Do NOT pretend you already booked or added anything to cart.\n\n"
        f"Conversation history:\n{formatted_history}\n\n"
        f"Previous recommendations (if any): {last_recs}\n\n"
        f"Current user message: {user_message}\n\n"
        "Reply clearly and concisely:"
    )
    res = _generate_with_fallback(
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.5),
    )
    return (res.text or "").strip()


def analyze_photo(image_bytes: bytes, caption: str = "", default_app: str = "blinkit") -> dict:
    prompt = caption or "Analyze this image (ticket/invoice for calendar, passport/visa for travel checklist, receipt/bill to split, or handwritten list) and extract structured JSON."
    response = _generate_with_fallback(
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type="image/jpeg"),
            prompt,
        ],
        config=types.GenerateContentConfig(
            system_instruction=_intent_system_prompt(default_app),
            response_mime_type="application/json",
            temperature=0.1,
        ),
    )
    return _clean_json(response.text)


def search_verified_trains(src: str, dst: str, dt: str, spec: str = "") -> dict:
    prompt = (
        f"{_today_context()}\n"
        f"List the top 4 real Indian Railways trains operating between '{src}' and '{dst}' on '{dt}' "
        f"(filter/preference: '{spec or 'best balance of rating, speed & price'}').\n"
        "Return ONLY JSON:\n"
        '{"route": "string", "travel_date": "string", "trains": ['
        '{"train_number": "string", "train_name": "string", "from_station": "string", "to_station": "string", '
        '"departure_time": "string", "arrival_time": "string", "duration": "string", '
        '"classes_and_fares": "string", "starting_fare_inr": 0, "best_for_tag": "string", "running_days": "Daily", "highlight_note": "string"}]}'
    )
    res = _generate_with_fallback(
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2),
    )
    return _clean_json(res.text)


def search_verified_flights(src: str, dst: str, dt: str, spec: str = "") -> dict:
    prompt = (
        f"{_today_context()}\n"
        f"List the top 4 realistic flights between '{src}' and '{dst}' on '{dt}' (preference: '{spec or 'best value & nonstop'}').\n"
        "Return ONLY JSON:\n"
        '{"route": "string", "travel_date": "string", "options": ['
        '{"airline_and_flight": "string", "origin_code": "string", "dest_code": "string", "departure_time": "string", "arrival_time": "string", '
        '"duration": "string", "stops_label": "Nonstop", "is_nonstop": true, "baggage_info": "string", '
        '"price_inr": 0, "best_for_tag": "string", "highlight_note": "string", "search_query": "string"}]}'
    )
    res = _generate_with_fallback(
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2),
    )
    return _clean_json(res.text)


def search_verified_cabs(src: str, dst: str, dt: str, spec: str = "") -> dict:
    prompt = (
        f"{_today_context()}\n"
        f"List the top 4 realistic intercity/airport cab options on MakeMyTrip from '{src}' to '{dst}' on '{dt}' (preference: '{spec or 'all car types'}').\n"
        "Return ONLY JSON:\n"
        '{"route": "string", "travel_date": "string", "options": ['
        '{"provider_and_car": "string", "car_category": "string", "pickup_point": "string", "drop_point": "string", '
        '"pickup_time": "09:00 AM", "drop_time": "11:30 AM", "distance_and_eta": "string", "inclusions": "string", '
        '"price_inr": 0, "best_for_tag": "string", "highlight_note": "string", "search_query": "string"}]}'
    )
    res = _generate_with_fallback(
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2),
    )
    return _clean_json(res.text)


def search_verified_buses(src: str, dst: str, dt: str, spec: str = "") -> dict:
    prompt = (
        f"{_today_context()}\n"
        f"List the top 4 realistic intercity bus options on MakeMyTrip from '{src}' to '{dst}' on '{dt}' (preference: '{spec or 'AC Sleeper / Seater'}').\n"
        "Return ONLY JSON:\n"
        '{"route": "string", "travel_date": "string", "options": ['
        '{"operator_name": "string", "bus_type": "string", "departure_time": "string", '
        '"arrival_time": "string", "duration": "string", "price_inr": 0, "search_query": "string"}]}'
    )
    res = _generate_with_fallback(
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.2),
    )
    return _clean_json(res.text)


def search_verified_hotels(dst: str, dt: str, bud: str = "", spec: str = "") -> dict:
    prompt = (
        f"{_today_context()}\n"
        f"List the top 4 real hotels/resorts in '{dst}' for dates '{dt}' (budget: '{bud or 'varied'}', preference: '{spec or 'top rated'}').\n"
        "Return ONLY JSON:\n"
        '{"city": "string", "stay_dates": "string", "nights_count": 2, "options": ['
        '{"hotel_name": "string", "star_category": "string", "neighborhood": "string", '
        '"room_type": "string", "amenities": ["Free Wi-Fi", "Breakfast", "Pool"], "price_per_night_inr": 0, '
        '"rating_score": "4.5", "review_count": "1,240", "best_for_tag": "string", "cancellation_policy": "Free Cancellation", "search_query": "string"}]}'
    )
    res = _generate_with_fallback(
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.25),
    )
    return _clean_json(res.text)


def search_verified_holiday_packages(dst: str, dt: str = "", bud: str = "", nights: int = 3) -> dict:
    prompt = (
        f"{_today_context()}\n"
        f"List the top 3–4 curated MakeMyTrip holiday packages for '{dst}' "
        f"(dates: '{dt or 'upcoming'}', budget: '{bud or 'varied'}', nights: {nights}).\n"
        "Return ONLY JSON:\n"
        '{"destination": "string", "options": ['
        '{"package_name": "string", "duration_label": "string", "inclusions": ["Flights", "Hotels", "Sightseeing"], '
        '"price_per_person_inr": 0, "rating_score": "4.5", "best_for_tag": "string", "search_query": "string"}]}'
    )
    res = _generate_with_fallback(
        contents=prompt,
        config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.25),
    )
    return _clean_json(res.text)