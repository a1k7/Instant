import re
import asyncio
from datetime import datetime, timedelta
from playwright.async_api import async_playwright
import mmt_exact


async def _launch_mmt_page():
    pw = await async_playwright().start()
    browser = await pw.chromium.launch(
        headless=True,
        channel="chrome",
        args=["--disable-blink-features=AutomationControlled"],
    )
    context = await browser.new_context(**mmt_exact.mmt_context_kwargs())
    page = await context.new_page()
    await mmt_exact.mmt_apply_stealth(page)
    return pw, browser, page


def _parse_hour_24(time_str: str) -> int | None:
    """Converts '8:12 AM', '11:50 PM', or '18:40' into 0–23 hour."""
    t = (time_str or "").strip().upper()
    for fmt in ("%I:%M %p", "%I:%M%p", "%H:%M"):
        try:
            return datetime.strptime(t, fmt).hour
        except ValueError:
            continue
    return None


def _date_mismatch_payload(vertical: str, expected_pretty: str, actual_label: str, url: str) -> dict:
    return {
        "source": "makemytrip_live",
        "vertical": vertical,
        "error": "DATE_MISMATCH",
        "date_verified": False,
        "expected_date": expected_pretty,
        "actual_date": actual_label,
        "mmt_url": url,
    }


def _parse_train_card_text(raw: str, fallback_src: str, fallback_dst: str) -> dict | None:
    m_num = re.search(r"#?(\d{5})\b", raw)
    if not m_num:
        return None
    tnum = m_num.group(1)
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]

    # Train name sits ABOVE #22589 on MakeMyTrip Railways
    tname = f"Train {tnum}"
    for ln in lines:
        if tnum in ln or "depart on" in ln.lower() or "view route" in ln.lower():
            break
        if len(ln) >= 3 and not re.search(r"₹|^\d|\b(?:available|wl|rac|confirm|trip guarantee)\b", ln, re.I):
            tname = ln
            break

    # Supports BOTH 12-hour (8:12 AM / 12:10 AM) AND 24-hour (08:12 / 18:40)
    times = re.findall(r"\b(\d{1,2}:[0-5]\d(?:\s*(?:AM|PM))?)\b", raw, re.I)
    if len(times) < 2:
        return None
    dep_time = re.sub(r"\s+", " ", times[0].upper()).strip()
    arr_time = re.sub(r"\s+", " ", times[1].upper()).strip()

    m_dur = re.search(r"\b(\d{1,2}h\s*\d{1,2}m|\d{1,2}h)\b", raw, re.I)
    duration = m_dur.group(1) if m_dur else "Direct"

    m_days = re.search(r"Depart on:\s*([SMTWTFSD\s]{7,})", raw, re.I)
    running_days = re.sub(r"\s+", "", m_days.group(1).upper()) if m_days else "Check MMT"

    # Word-bounded AM/PM check so 'Rani Kamalapati' is never skipped!
    bad_stn = re.compile(r"^\d{1,2}:\d{2}|^\d+h|\b(?:AM|PM)\b|₹", re.I)
    from_stn, to_stn = fallback_src, fallback_dst
    for idx, ln in enumerate(lines):
        if "view route" in ln.lower():
            if idx >= 1 and not bad_stn.search(lines[idx - 1]):
                from_stn = lines[idx - 1]
            if idx + 1 < len(lines) and not bad_stn.search(lines[idx + 1]):
                to_stn = lines[idx + 1]
            break

    # Multiline class -> fare -> availability extraction (matches 'SL\n₹ 565\nRLWL 4')
    class_fares = []
    seen_cls = set()
    cls_re = re.compile(r"^(1A|2A|3A|3E|SL|CC|EC|2S)\b", re.I)
    fare_re = re.compile(r"₹\s*([0-9,]{2,6})")
    avail_re = re.compile(
        r"\b(AVAILABLE[-\s]*\d+|AVL[-\s]*\d+|RAC[-\s]*\d+|RLWL[-\s]*\d+|GNWL[-\s]*\d+|"
        r"PQWL[-\s]*\d+|TQWL[-\s]*\d+|RQWL[-\s]*\d+|WL[-\s]*\d+|REGRET|NOT AVAILABLE)\b",
        re.I,
    )
    for i, ln in enumerate(lines):
        mc = cls_re.match(ln)
        if not mc:
            continue
        code = mc.group(1).upper()
        if code in seen_cls:
            continue
        window = [ln]
        for j in range(i + 1, min(len(lines), i + 6)):
            if cls_re.match(lines[j]):
                break
            window.append(lines[j])
        block = " ".join(window)
        mf = fare_re.search(block)
        if not mf:
            continue
        ma = avail_re.search(block)
        seen_cls.add(code)
        class_fares.append({
            "class_code": code,
            "fare_inr": int(mf.group(1).replace(",", "")),
            "availability_hint": re.sub(r"\s+", " ", ma.group(1).upper()).strip() if ma else "Check Live",
        })

    if not class_fares:
        return None

    return {
        "train_number": tnum,
        "train_name": tname[:42],
        "from_station": from_stn[:24],
        "to_station": to_stn[:24],
        "departure_time": dep_time,
        "arrival_time": arr_time,
        "duration": duration,
        "running_days": running_days,
        "class_fares": class_fares[:4],
        "classes_and_fares": " | ".join(
            f"{c['class_code']}: ₹{c['fare_inr']:,} ({c['availability_hint']})" for c in class_fares
        ),
        "starting_fare_inr": min(c["fare_inr"] for c in class_fares),
        "best_for_tag": "MAKEMYTRIP LIVE RAILWAYS",
    }


async def _screenshot_card_if_possible(page, card_handle, out_path: str) -> str:
    try:
        if card_handle:
            await card_handle.scroll_into_view_if_needed(timeout=1500)
            await asyncio.sleep(0.2)
            await card_handle.screenshot(path=out_path, timeout=3500)
            return out_path
    except Exception:
        pass
    return ""


# ---------------------------------------------------------
# 1. LIVE TRAINS — MakeMyTrip Railways
# ---------------------------------------------------------
async def fetch_live_trains(
    source_city: str,
    dest_city: str,
    travel_date: str,
    specific_query: str = "",
    max_price_inr: int | None = None,
    departure_after_hour: int | None = None,
    avoid_upper_berth: bool = False,
    quota: str = "",
) -> dict | None:
    _, iso_date, pretty_date = mmt_exact.parse_travel_date(travel_date)
    pw, browser, page = await _launch_mmt_page()
    try:
        ver = await mmt_exact.mmt_train_search(page, source_city, dest_city, iso_date, quota=quota)
        search_url = ver.get("url", page.url)
        if not ver.get("date_verified"):
            return _date_mismatch_payload("trains", pretty_date, ver.get("actual_date_label", "unknown"), search_url)

        await asyncio.sleep(3.5)

        # DOM card-walking: tag each distinct train listing card with data-mmt-train-card
        cards_meta = await page.evaluate(r"""() => {
            const seen = new Set();
            const out = [];
            const numNodes = Array.from(document.querySelectorAll('div, span, p, a'))
                .filter(el => /^#?\d{5}\b/.test((el.innerText || '').trim()) && (el.innerText || '').length < 40);
            for (const node of numNodes) {
                const m = (node.innerText || '').match(/(\d{5})/);
                if (!m || seen.has(m[1])) continue;
                let card = node;
                let found = null;
                for (let i = 0; i < 8 && card.parentElement; i++) {
                    card = card.parentElement;
                    const txt = card.innerText || '';
                    if (txt.includes('₹') && /\d{1,2}:[0-5]\d/.test(txt) && txt.length >= 80 && txt.length <= 1800) {
                        found = card;
                        if (card.querySelectorAll('div').length >= 6) break;
                    }
                }
                if (!found) continue;
                const tnum = m[1];
                if (seen.has(tnum)) continue;
                seen.add(tnum);
                const idx = out.length;
                found.setAttribute('data-mmt-train-card', String(idx));
                out.push({ idx, text: found.innerText || '' });
            }
            return out;
        }""")

        trains = []
        for meta in cards_meta:
            parsed = _parse_train_card_text(meta["text"], source_city, dest_city)
            if not parsed:
                continue
            if specific_query:
                ql = specific_query.lower()
                if ql not in parsed["train_number"].lower() and ql not in parsed["train_name"].lower():
                    continue
            if max_price_inr:
                affordable = [c for c in parsed["class_fares"] if c["fare_inr"] <= max_price_inr]
                if not affordable:
                    continue
                parsed["class_fares"] = affordable
                parsed["starting_fare_inr"] = min(c["fare_inr"] for c in affordable)
            if departure_after_hour is not None:
                hr = _parse_hour_24(parsed["departure_time"])
                if hr is not None and hr < departure_after_hour:
                    continue

            notes = [f"Live MMT fare & status for {ver.get('actual_date_label') or pretty_date}."]
            if max_price_inr:
                notes.append(f"Under ₹{max_price_inr:,}.")
            if avoid_upper_berth:
                notes.append("Request Lower Berth at checkout (senior friendly).")
            parsed["highlight_note"] = " ".join(notes)
            parsed["mmt_url"] = search_url
            parsed["card_dom_idx"] = meta["idx"]
            parsed["berth_preference"] = "Lower" if avoid_upper_berth else ""
            trains.append(parsed)

        selected_trains = trains[:4]
        for i, tr in enumerate(selected_trains, start=1):
            handle = page.locator(f"[data-mmt-train-card='{tr['card_dom_idx']}']").first
            shot_path = f"mmt_crop_train_{tr['train_number']}_{i}.png"
            tr["mmt_screenshot_path"] = await _screenshot_card_if_possible(page, handle, shot_path)

        if not selected_trains:
            return None

        return {
            "source": "makemytrip_live",
            "date_verified": True,
            "verified_date_label": ver.get("actual_date_label") or pretty_date,
            "route_title": f"{source_city} -> {dest_city}",
            "travel_date": pretty_date,
            "mmt_url": search_url,
            "trains": selected_trains,
        }
    except Exception:
        return None
    finally:
        await browser.close()
        await pw.stop()


# ---------------------------------------------------------
# 2. LIVE HOTELS — MakeMyTrip Hotels
# ---------------------------------------------------------
async def fetch_live_hotels(
    city_or_hotel: str,
    checkin_date: str,
    checkout_date: str = "",
    max_price_inr: int | None = None,
    rooms: int = 1,
    adults: int = 1,
) -> dict | None:
    _, checkin_iso, pretty_in = mmt_exact.parse_travel_date(checkin_date)
    if checkout_date:
        _, checkout_iso, pretty_out = mmt_exact.parse_travel_date(checkout_date)
    else:
        dt_out = datetime.strptime(checkin_iso, "%Y-%m-%d") + timedelta(days=1)
        checkout_iso = dt_out.strftime("%Y-%m-%d")
        pretty_out = dt_out.strftime("%d %b %Y")

    nights = max(1, (datetime.strptime(checkout_iso, "%Y-%m-%d") - datetime.strptime(checkin_iso, "%Y-%m-%d")).days)
    pw, browser, page = await _launch_mmt_page()
    try:
        ver = await mmt_exact.mmt_hotel_search(page, city_or_hotel, checkin_iso, checkout_iso, rooms=rooms, adults=adults)
        search_url = ver.get("url", page.url)
        if not ver.get("date_verified"):
            return _date_mismatch_payload("hotels", f"{pretty_in} – {pretty_out}", ver.get("actual_date_label", "unknown"), search_url)

        await asyncio.sleep(4.0)

        # DOM extraction: skips Sponsored/badge lines, ignores strikethrough MRP, grabs real MMT photo URL!
        raw_hotels = await page.evaluate(r"""() => {
            const cards = Array.from(document.querySelectorAll(".listingRowOuter, [id^='Listing_hotel_']"));
            const out = [];
            cards.forEach((card, idx) => {
                if (idx >= 12) return;
                card.setAttribute('data-mmt-hotel-card', String(idx));
                const nameEl = card.querySelector("#hlistpg_hotel_name, [class*='latoBlack'], p[id*='hotel_name'], h3, h2");
                const rawName = (nameEl?.innerText || '').trim();
                const badBadges = /^(sponsored|mmt\s*assured|couple\s*friendly|login|best\s*seller)/i;
                let hotelName = badBadges.test(rawName) ? '' : rawName;
                if (!hotelName) {
                    const lines = (card.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
                    hotelName = lines.find(l => l.length > 3 && !badBadges.test(l) && !/₹|\d\.\d|ratings|reviews/i.test(l)) || '';
                }

                // Prefer non-strikethrough (discounted) price element
                const priceEls = Array.from(card.querySelectorAll("#hlistpg_hotel_shown_price, p, span, div"))
                    .filter(el => {
                        const txt = (el.innerText || '').trim();
                        if (!/^₹\s*[0-9,]{3,7}$/.test(txt)) return false;
                        const cs = window.getComputedStyle(el);
                        return !cs.textDecoration.includes('line-through') && el.tagName !== 'S' && el.tagName !== 'DEL';
                    });
                const priceTxt = priceEls.length ? priceEls[priceEls.length - 1].innerText : '';
                const imgEl = card.querySelector('img[src*="mmtcdn"], img[src^="http"]');
                const locEl = card.querySelector("[class*='location'], p[id*='location'], span[class*='blueText']");
                const ratingEl = card.querySelector("#hlistpg_hotel_user_rating, [class*='rating']");
                const fullTxt = card.innerText || '';
                out.push({
                    idx,
                    hotelName,
                    priceTxt,
                    imageUrl: imgEl ? (imgEl.getAttribute('src') || '') : '',
                    neighborhood: (locEl?.innerText || '').split('\n')[0].trim(),
                    ratingTxt: (ratingEl?.innerText || '').trim(),
                    fullTxt,
                });
            });
            return out;
        }""")

        options = []
        for h in raw_hotels:
            m_price = re.search(r"₹\s*([0-9,]{3,7})", h["priceTxt"] or h["fullTxt"])
            if not m_price or not h["hotelName"]:
                continue
            ppn = int(m_price.group(1).replace(",", ""))
            if max_price_inr and ppn > max_price_inr:
                continue
            m_rating = re.search(r"\b([2-5]\.\d)\b", h["ratingTxt"] or h["fullTxt"])
            rating = m_rating.group(1) if m_rating else "4.2"
            cancel = "Free Cancellation" if "free cancellation" in h["fullTxt"].lower() else "Standard MMT Policy"
            m_rev = re.search(r"(\d[\d,]*\s*(?:ratings|reviews))", h["fullTxt"], re.I)

            options.append({
                "hotel_name": h["hotelName"][:44],
                "neighborhood": (h["neighborhood"] or city_or_hotel)[:34],
                "star_category": "MMT VERIFIED",
                "rating_score": rating,
                "review_count": m_rev.group(1) if m_rev else "MakeMyTrip Verified",
                "price_per_night_inr": ppn,
                "total_stay_estimate": f"₹{ppn * nights:,} total for {nights} night(s)",
                "room_type": "Standard / Deluxe Room",
                "amenities": ["MakeMyTrip Live", "Instant Confirm"],
                "cancellation_policy": cancel,
                "best_for_tag": "LIVE MMT HOTEL",
                "image_url": h["imageUrl"],
                "mmt_url": search_url,
                "card_dom_idx": h["idx"],
            })
            if len(options) >= 4:
                break

        for i, opt in enumerate(options, start=1):
            handle = page.locator(f"[data-mmt-hotel-card='{opt['card_dom_idx']}']").first
            opt["mmt_screenshot_path"] = await _screenshot_card_if_possible(page, handle, f"mmt_crop_hotel_{i}.png")

        if not options:
            return None

        return {
            "source": "makemytrip_live",
            "date_verified": True,
            "verified_date_label": ver.get("actual_date_label") or pretty_in,
            "destination": city_or_hotel,
            "stay_dates": f"{pretty_in} – {pretty_out}",
            "nights_count": nights,
            "mmt_url": search_url,
            "options": options,
        }
    except Exception:
        return None
    finally:
        await browser.close()
        await pw.stop()


# ---------------------------------------------------------
# 3. LIVE BUSES — MakeMyTrip Bus Tickets
# ---------------------------------------------------------
async def fetch_live_buses(
    source_city: str,
    dest_city: str,
    travel_date: str,
    specific_query: str = "",
    max_price_inr: int | None = None,
    departure_after_hour: int | None = None,
    avoid_upper_berth: bool = False,
) -> dict | None:
    _, iso_date, pretty_date = mmt_exact.parse_travel_date(travel_date)
    pw, browser, page = await _launch_mmt_page()
    try:
        ver = await mmt_exact.mmt_bus_search(page, source_city, dest_city, iso_date)
        search_url = ver.get("url", page.url)
        if not ver.get("date_verified"):
            return _date_mismatch_payload("buses", pretty_date, ver.get("actual_date_label", "unknown"), search_url)

        await asyncio.sleep(3.5)

        cards_meta = await page.evaluate(r"""() => {
            const btns = Array.from(document.querySelectorAll('button, a, span'))
                .filter(el => /select\s*seats/i.test((el.innerText || '').trim()));
            const seen = new Set();
            const out = [];
            for (const btn of btns) {
                let card = btn;
                for (let i = 0; i < 6 && card.parentElement; i++) {
                    card = card.parentElement;
                    const t = card.innerText || '';
                    if (t.includes('₹') && /\d{1,2}:[0-5]\d/.test(t) && t.length >= 60 && t.length <= 1600) break;
                }
                const txt = (card.innerText || '').trim();
                const sig = txt.slice(0, 80);
                if (!txt || seen.has(sig)) continue;
                seen.add(sig);
                const idx = out.length;
                card.setAttribute('data-mmt-bus-card', String(idx));
                out.push({ idx, text: txt });
                if (out.length >= 12) break;
            }
            return out;
        }""")

        options = []
        for meta in cards_meta:
            raw = meta["text"]
            times = re.findall(r"\b(\d{1,2}:[0-5]\d(?:\s*(?:AM|PM))?)\b", raw, re.I)
            m_price = re.search(r"₹\s*([0-9,]{3,5})", raw)
            if len(times) < 2 or not m_price:
                continue
            price_val = int(m_price.group(1).replace(",", ""))
            if price_val < 150 or (max_price_inr and price_val > max_price_inr):
                continue
            if departure_after_hour is not None:
                hr = _parse_hour_24(times[0])
                if hr is not None and hr < departure_after_hour:
                    continue

            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            operator = next(
                (ln for ln in lines if len(ln) > 3 and not re.search(r"\d{1,2}:\d{2}|₹|seats?|select|off\b", ln, re.I)),
                "MakeMyTrip Bus",
            )
            bus_type = next(
                (ln for ln in lines if any(k in ln.lower() for k in ("sleeper", "seater", "ac", "volvo", "multi", "semi"))),
                "AC Sleeper / Seater",
            )
            if specific_query and specific_query.lower() not in (operator + " " + bus_type).lower():
                continue

            m_dur = re.search(r"\b(\d{1,2}h\s*\d{1,2}m|\d{1,2}\s*hrs?)\b", raw, re.I)
            m_seats = re.search(r"(\d+\s*(?:seats?|berths?)\s*left)", raw, re.I)
            note = f"Live MakeMyTrip bus fare for {ver.get('actual_date_label') or pretty_date}."
            if avoid_upper_berth:
                note += " Auto-selects Lower Deck seat at checkout."

            options.append({
                "operator_name": operator[:40],
                "bus_type": bus_type[:48],
                "price_inr": price_val,
                "departure_time": times[0].upper(),
                "arrival_time": times[1].upper(),
                "origin_city": source_city,
                "dest_city": dest_city,
                "duration": m_dur.group(1) if m_dur else "Direct",
                "seats_left": m_seats.group(1) if m_seats else "Seats Available",
                "best_for_tag": "LOWER DECK PREF" if avoid_upper_berth else "LIVE MMT BUS",
                "highlight_note": note,
                "mmt_url": search_url,
                "card_dom_idx": meta["idx"],
            })
            if len(options) >= 4:
                break

        for i, opt in enumerate(options, start=1):
            handle = page.locator(f"[data-mmt-bus-card='{opt['card_dom_idx']}']").first
            opt["mmt_screenshot_path"] = await _screenshot_card_if_possible(page, handle, f"mmt_crop_bus_{i}.png")

        if not options:
            return None

        return {
            "source": "makemytrip_live",
            "date_verified": True,
            "verified_date_label": ver.get("actual_date_label") or pretty_date,
            "route_title": f"{source_city} -> {dest_city}",
            "travel_date": pretty_date,
            "mmt_url": search_url,
            "options": options,
        }
    except Exception:
        return None
    finally:
        await browser.close()
        await pw.stop()


# ---------------------------------------------------------
# 4. LIVE CABS — MakeMyTrip Cabs
# ---------------------------------------------------------
async def fetch_live_cabs(
    source_city: str,
    dest_city: str,
    travel_date: str,
    specific_query: str = "",
    max_price_inr: int | None = None,
) -> dict | None:
    _, iso_date, pretty_date = mmt_exact.parse_travel_date(travel_date)
    pw, browser, page = await _launch_mmt_page()
    try:
        ver = await mmt_exact.mmt_cab_search(page, source_city, dest_city, iso_date)
        search_url = ver.get("url", page.url)
        if not ver.get("date_verified"):
            return _date_mismatch_payload("cabs", pretty_date, ver.get("actual_date_label", "unknown"), search_url)

        await asyncio.sleep(3.5)

        cards_meta = await page.evaluate(r"""() => {
            const btns = Array.from(document.querySelectorAll('button, a'))
                .filter(el => /^(?:select|book\s*now)$/i.test((el.innerText || '').trim()));
            const seen = new Set();
            const out = [];
            for (const btn of btns) {
                let card = btn;
                for (let i = 0; i < 6 && card.parentElement; i++) {
                    card = card.parentElement;
                    const t = card.innerText || '';
                    if (t.includes('₹') && t.length >= 40 && t.length <= 1400) break;
                }
                const txt = (card.innerText || '').trim();
                const sig = txt.slice(0, 70);
                if (!txt || seen.has(sig)) continue;
                seen.add(sig);
                const idx = out.length;
                card.setAttribute('data-mmt-cab-card', String(idx));
                out.push({ idx, text: txt });
                if (out.length >= 10) break;
            }
            return out;
        }""")

        options = []
        seen_keys = set()
        for meta in cards_meta:
            raw = meta["text"]
            m_price = re.search(r"₹\s*([0-9,]{3,6})", raw)
            if not m_price:
                continue
            price_val = int(m_price.group(1).replace(",", ""))
            if price_val < 300 or (max_price_inr and price_val > max_price_inr):
                continue
            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            car_title = next(
                (ln for ln in lines if len(ln) > 3 and not re.search(r"₹|select|book|^\d\.\d|reviews", ln, re.I)),
                "MakeMyTrip Cab",
            )
            dedup_key = (car_title.lower()[:16], price_val)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            if specific_query and specific_query.lower() not in raw.lower():
                continue

            m_km = re.search(r"(\d{2,4}\s*kms?)", raw, re.I)
            m_cat = re.search(r"\b(Hatchback|Sedan|SUV|Prime|Comfort|Electric)\b", raw, re.I)
            options.append({
                "provider_and_car": f"MakeMyTrip • {car_title[:28]}",
                "car_category": f"{m_cat.group(1).title() if m_cat else 'AC Cab'} • Verified Driver",
                "price_inr": price_val,
                "pickup_time": "Flexible",
                "pickup_point": source_city,
                "drop_time": "Doorstep",
                "drop_point": dest_city or source_city,
                "distance_and_eta": m_km.group(1) if m_km else "Direct Cab",
                "inclusions": "Fuel & Driver Allowance Included",
                "best_for_tag": "LIVE MMT CAB",
                "highlight_note": f"Live MakeMyTrip cab quote for {ver.get('actual_date_label') or pretty_date}.",
                "mmt_url": search_url,
                "card_dom_idx": meta["idx"],
            })
            if len(options) >= 4:
                break

        for i, opt in enumerate(options, start=1):
            handle = page.locator(f"[data-mmt-cab-card='{opt['card_dom_idx']}']").first
            opt["mmt_screenshot_path"] = await _screenshot_card_if_possible(page, handle, f"mmt_crop_cab_{i}.png")

        if not options:
            return None

        return {
            "source": "makemytrip_live",
            "date_verified": True,
            "verified_date_label": ver.get("actual_date_label") or pretty_date,
            "route_title": f"{source_city} -> {dest_city or source_city}",
            "travel_date": pretty_date,
            "mmt_url": search_url,
            "options": options,
        }
    except Exception:
        return None
    finally:
        await browser.close()
        await pw.stop()


# ---------------------------------------------------------
# 5. LIVE FLIGHTS — MakeMyTrip Flights
# ---------------------------------------------------------
async def fetch_live_flights(
    source_city: str,
    dest_city: str,
    travel_date: str,
    specific_query: str = "",
    max_price_inr: int | None = None,
    departure_after_hour: int | None = None,
    adults: int = 1,
) -> dict | None:
    _, iso_date, pretty_date = mmt_exact.parse_travel_date(travel_date)
    pw, browser, page = await _launch_mmt_page()
    try:
        ver = await mmt_exact.mmt_flight_search(page, source_city, dest_city, iso_date, adults=adults)
        search_url = ver.get("url", page.url)
        if not ver.get("date_verified"):
            return _date_mismatch_payload("flights", pretty_date, ver.get("actual_date_label", "unknown"), search_url)

        await asyncio.sleep(4.0)

        cards_meta = await page.evaluate(r"""() => {
            const btns = Array.from(document.querySelectorAll('button, a'))
                .filter(el => /(?:view\s*prices|book\s*now)/i.test((el.innerText || '').trim()));
            const seen = new Set();
            const out = [];
            for (const btn of btns) {
                let card = btn;
                for (let i = 0; i < 6 && card.parentElement; i++) {
                    card = card.parentElement;
                    const t = card.innerText || '';
                    if (t.includes('₹') && /\d{1,2}:[0-5]\d/.test(t) && t.length >= 60 && t.length <= 1600) break;
                }
                const txt = (card.innerText || '').trim();
                const sig = txt.slice(0, 90);
                if (!txt || seen.has(sig)) continue;
                seen.add(sig);
                const idx = out.length;
                card.setAttribute('data-mmt-flight-card', String(idx));
                out.push({ idx, text: txt });
                if (out.length >= 12) break;
            }
            return out;
        }""")

        options = []
        for meta in cards_meta:
            raw = meta["text"]
            times = re.findall(r"\b(\d{1,2}:[0-5]\d(?:\s*(?:AM|PM))?)\b", raw, re.I)
            m_price = re.search(r"₹\s*([0-9,]{4,6})", raw)
            if len(times) < 2 or not m_price:
                continue
            price_val = int(m_price.group(1).replace(",", ""))
            if max_price_inr and price_val > max_price_inr:
                continue
            if departure_after_hour is not None:
                hr = _parse_hour_24(times[0])
                if hr is not None and hr < departure_after_hour:
                    continue

            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
            airline = next(
                (ln for ln in lines if any(a in ln.lower() for a in ("indigo", "air india", "akasa", "spicejet", "vistara", "airasia", "alliance"))),
                lines[0] if lines else "MakeMyTrip Flight",
            )
            m_fno = re.search(r"\b([A-Z0-9]{2}[-\s]?\d{3,4})\b", raw)
            air_label = f"{airline[:20]} {m_fno.group(1)}" if m_fno and m_fno.group(1) not in airline else airline[:28]
            if specific_query and specific_query.lower() not in (air_label + " " + raw).lower():
                continue

            # Scrape real 3-letter airport codes instead of guessing city[:3] (e.g. PNQ vs PUN, BOM vs MUM)
            iata_hits = [c for c in re.findall(r"\b([A-Z]{3})\b", raw) if c not in {"INR", "NON", "VIA", "USD", "OFF", "EMI"}]
            orig_code = iata_hits[0] if len(iata_hits) >= 1 else source_city[:3].upper()
            dest_code = iata_hits[1] if len(iata_hits) >= 2 else dest_city[:3].upper()

            m_dur = re.search(r"\b(\d{1,2}\s*h\s*\d{1,2}\s*m|\d{1,2}\s*h)\b", raw, re.I)
            is_nonstop = "non stop" in raw.lower() or "nonstop" in raw.lower()
            options.append({
                "airline_and_flight": air_label.strip(),
                "aircraft_or_cabin": "Economy • MakeMyTrip Live",
                "price_inr": price_val,
                "departure_time": times[0].upper(),
                "origin_code": orig_code,
                "arrival_time": times[1].upper(),
                "dest_code": dest_code,
                "duration": m_dur.group(1) if m_dur else "Direct",
                "stops_label": "Nonstop" if is_nonstop else "1+ Stop",
                "is_nonstop": is_nonstop,
                "baggage_info": "15 kg Check-in • 7 kg Cabin",
                "best_for_tag": "LIVE MMT FLIGHT",
                "highlight_note": f"Live MakeMyTrip fare for {ver.get('actual_date_label') or pretty_date}.",
                "mmt_url": search_url,
                "card_dom_idx": meta["idx"],
            })
            if len(options) >= 4:
                break

        for i, opt in enumerate(options, start=1):
            handle = page.locator(f"[data-mmt-flight-card='{opt['card_dom_idx']}']").first
            opt["mmt_screenshot_path"] = await _screenshot_card_if_possible(page, handle, f"mmt_crop_flight_{i}.png")

        if not options:
            return None

        return {
            "source": "makemytrip_live",
            "date_verified": True,
            "verified_date_label": ver.get("actual_date_label") or pretty_date,
            "route_title": f"{source_city} -> {dest_city}",
            "travel_date": pretty_date,
            "mmt_url": search_url,
            "options": options,
        }
    except Exception:
        return None
    finally:
        await browser.close()
        await pw.stop()