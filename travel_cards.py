import os
import io
import math
import requests
from PIL import Image, ImageDraw, ImageFont


def _load_font(size: int, bold: bool = False):
    candidates = [
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
        "/System/Library/Fonts/Kohinoor.ttc",
        "/Library/Fonts/Arial Unicode.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _load_rupee_font(size: int, bold: bool = True):
    candidates = [
        "/System/Library/Fonts/Kohinoor.ttc",
        "/System/Library/Fonts/Supplemental/DevanagariMT.ttc",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except Exception:
                pass
    return _load_font(size, bold=bold)


def _draw_star(draw: ImageDraw.ImageDraw, cx: float, cy: float, outer_r: float, fill=(234, 179, 8)):
    inner_r = outer_r * 0.42
    pts = []
    for i in range(10):
        angle = math.radians(-90 + i * 36)
        r = outer_r if i % 2 == 0 else inner_r
        pts.append((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    draw.polygon(pts, fill=fill)


def _draw_dotted_line(draw: ImageDraw.ImageDraw, x1: int, x2: int, y: int, color=(203, 213, 225)):
    for x in range(x1, x2, 10):
        draw.line([(x, y), (min(x + 4, x2), y)], fill=color, width=3)


def _crop_to_banner(pil_img: Image.Image, width: int, height: int) -> Image.Image:
    target_ratio = width / height
    src_w, src_h = pil_img.size
    src_ratio = src_w / src_h
    if src_ratio > target_ratio:
        new_w = int(src_h * target_ratio)
        left = (src_w - new_w) // 2
        pil_img = pil_img.crop((left, 0, left + new_w, src_h))
    else:
        new_h = int(src_w / target_ratio)
        top = (src_h - new_h) // 2
        pil_img = pil_img.crop((0, top, src_w, top + new_h))
    return pil_img.resize((width, height), Image.Resampling.LANCZOS)


def _fetch_real_hotel_photo(hotel_name: str, neighborhood: str, width: int, height: int, seed_idx: int) -> Image.Image:
    fallback_queries = [
        f"{hotel_name} hotel",
        f"{neighborhood} beach resort pool",
        "luxury resort swimming pool hotel exterior",
        "boutique hotel room luxury interior",
        "tropical beach resort palm trees pool",
        "five star hotel lobby architecture",
    ]
    search_terms = [fallback_queries[0], fallback_queries[1], fallback_queries[2 + (seed_idx % 4)]]

    headers = {"User-Agent": "InstinctTravelBot/2.0 (contact@instinct.ai)"}
    for q in search_terms:
        try:
            resp = requests.get(
                "https://commons.wikimedia.org/w/api.php",
                params={
                    "action": "query",
                    "format": "json",
                    "generator": "search",
                    "gsrnamespace": 6,
                    "gsrsearch": f"filetype:bitmap {q}",
                    "gsrlimit": 6,
                    "prop": "imageinfo",
                    "iiprop": "url|mime",
                    "iiurlwidth": 960,
                },
                headers=headers,
                timeout=4,
            )
            pages = resp.json().get("query", {}).get("pages", {})
            for page in pages.values():
                title_lower = page.get("title", "").lower()
                if any(bad in title_lower for bad in ("logo", "icon", "map", "flag", "svg", "diagram", "wordmark")):
                    continue
                ii = (page.get("imageinfo") or [{}])[0]
                if ii.get("mime") != "image/jpeg":
                    continue
                thumb_url = ii.get("thumburl") or ii.get("url")
                if not thumb_url:
                    continue
                img_resp = requests.get(thumb_url, headers=headers, timeout=4)
                pil_img = Image.open(io.BytesIO(img_resp.content)).convert("RGB")
                if pil_img.width >= 400 and pil_img.height >= 220:
                    return _crop_to_banner(pil_img, width, height)
        except Exception:
            continue

    banner = Image.new("RGB", (width, height), (15, 23, 42))
    d = ImageDraw.Draw(banner)
    for y in range(height):
        t = y / height
        d.line([(0, y), (width, y)], fill=(int(15 + 25 * t), int(23 + 45 * t), int(42 + 65 * t)))
    return banner


def _load_mmt_or_fallback_hotel_photo(opt: dict, width: int, height: int, seed_idx: int) -> Image.Image:
    mmt_img_url = (opt.get("image_url") or "").strip()
    if mmt_img_url.startswith("http"):
        try:
            resp = requests.get(mmt_img_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=5)
            if resp.status_code == 200:
                pil_img = Image.open(io.BytesIO(resp.content)).convert("RGB")
                if pil_img.width >= 200 and pil_img.height >= 120:
                    return _crop_to_banner(pil_img, width, height)
        except Exception:
            pass
    return _fetch_real_hotel_photo(
        opt.get("hotel_name", "Hotel"),
        opt.get("neighborhood", "India"),
        width,
        height,
        seed_idx,
    )


def get_mmt_card_screenshots(search_data: dict) -> list[str]:
    items = search_data.get("trains") or search_data.get("options") or []
    return [
        it["mmt_screenshot_path"]
        for it in items
        if it.get("mmt_screenshot_path") and os.path.exists(it["mmt_screenshot_path"])
    ]


def _apply_bottom_scrim(banner: Image.Image, scrim_height: int = 150) -> Image.Image:
    w, h = banner.size
    overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    od = ImageDraw.Draw(overlay)
    start_y = max(0, h - scrim_height)
    for y in range(start_y, h):
        alpha = int(215 * ((y - start_y) / scrim_height) ** 1.3)
        od.line([(0, y), (w, y)], fill=(10, 15, 28, alpha))
    combined = Image.alpha_composite(banner.convert("RGBA"), overlay)
    return combined.convert("RGB")


def generate_flight_flashcard_images(user_id: int, search_data: dict) -> list[str]:
    """Renders top 3–4 Flight flashcards with Nonstop / 1 Stop indicator and baggage details."""
    options = search_data.get("options", [])[:4]
    travel_date = search_data.get("verified_date_label") or search_data.get("travel_date") or "Upcoming"
    image_paths = []

    W, H = 960, 740
    bg_outer = (241, 245, 249)
    card_bg = (255, 255, 255)
    border_clr = (226, 232, 240)
    ink_dark = (15, 23, 42)
    ink_muted = (100, 116, 139)
    ink_subtle = (148, 163, 184)
    fare_green = (22, 163, 74)
    badge_bg = (15, 23, 42)

    f_num = _load_font(26, bold=True)
    f_header = _load_font(30, bold=True)
    f_fare = _load_rupee_font(32, bold=True)
    f_date = _load_font(22, bold=False)
    f_time = _load_font(44, bold=True)
    f_station = _load_font(25, bold=True)
    f_dur = _load_font(22, bold=True)
    f_stop = _load_font(20, bold=True)
    f_tag = _load_font(21, bold=True)
    f_footer = _load_font(22, bold=False)
    f_brand = _load_font(28, bold=True)

    for idx, opt in enumerate(options, start=1):
        img = Image.new("RGB", (W, H), bg_outer)
        draw = ImageDraw.Draw(img)

        pad = 24
        draw.rounded_rectangle([pad, pad, W - pad, H - pad], radius=36, fill=card_bg, outline=border_clr, width=3)

        bx, by, bs = 64, 62, 52
        draw.rounded_rectangle([bx, by, bx + bs, by + bs], radius=14, fill=badge_bg)
        num_str = str(idx)
        nb = draw.textbbox((0, 0), num_str, font=f_num)
        draw.text((bx + (bs - (nb[2] - nb[0])) / 2, by + (bs - (nb[3] - nb[1])) / 2 - 3), num_str, fill=(255, 255, 255), font=f_num)

        title = str(opt.get("airline_and_flight", "Flight"))
        if len(title) > 25:
            title = title[:24] + "…"
        draw.text((134, 70), title, fill=ink_dark, font=f_header)

        price_inr = opt.get("price_inr", 0)
        fare_str = f"₹{price_inr:,}" if price_inr else "Check Live"
        fb = draw.textbbox((0, 0), fare_str, font=f_fare)
        draw.text((W - 64 - (fb[2] - fb[0]), 66), fare_str, fill=fare_green, font=f_fare)

        draw.line([(64, 144), (W - 64, 144)], fill=(241, 245, 249), width=3)

        draw.text((64, 180), travel_date, fill=ink_muted, font=f_date)
        arr_lbl = "Arrival"
        ab = draw.textbbox((0, 0), arr_lbl, font=f_date)
        draw.text((W - 64 - (ab[2] - ab[0]), 180), arr_lbl, fill=ink_muted, font=f_date)

        dep_t = str(opt.get("departure_time", "--:--"))
        arr_t = str(opt.get("arrival_time", "--:--"))
        draw.text((64, 218), dep_t, fill=ink_dark, font=f_time)
        atb = draw.textbbox((0, 0), arr_t, font=f_time)
        draw.text((W - 64 - (atb[2] - atb[0]), 218), arr_t, fill=ink_dark, font=f_time)

        dur = str(opt.get("duration", ""))
        db = draw.textbbox((0, 0), dur, font=f_dur)
        draw.text(((W - (db[2] - db[0])) / 2, 198), dur, fill=ink_dark, font=f_dur)

        _draw_dotted_line(draw, 255, W - 255, 242)

        stops_txt = str(opt.get("stops_label", "Nonstop")).upper()
        is_nonstop = bool(opt.get("is_nonstop", "nonstop" in stops_txt.lower()))
        stop_bg = (220, 252, 231) if is_nonstop else (254, 243, 199)
        stop_fg = (22, 101, 52) if is_nonstop else (146, 64, 14)
        sb = draw.textbbox((0, 0), stops_txt, font=f_stop)
        sw = (sb[2] - sb[0]) + 28
        sx = (W - sw) / 2
        draw.rounded_rectangle([sx, 262, sx + sw, 300], radius=10, fill=stop_bg)
        draw.text((sx + 14, 269), stops_txt, fill=stop_fg, font=f_stop)

        orig = str(opt.get("origin_code", ""))
        dest = str(opt.get("dest_code", ""))
        draw.text((64, 286), orig, fill=ink_muted, font=f_station)
        dsb = draw.textbbox((0, 0), dest, font=f_station)
        draw.text((W - 64 - (dsb[2] - dsb[0]), 286), dest, fill=ink_muted, font=f_station)

        tag_text = (opt.get("best_for_tag") or stops_txt).upper()
        tb = draw.textbbox((0, 0), tag_text, font=f_tag)
        pill_w = (tb[2] - tb[0]) + 32
        draw.rounded_rectangle([64, 375, 64 + pill_w, 421], radius=12, fill=(239, 246, 255))
        draw.text((80, 385), tag_text, fill=(29, 78, 216), font=f_tag)

        baggage = str(opt.get("baggage_info", "15 kg Check-in"))
        bb = draw.textbbox((0, 0), baggage[:34], font=f_date)
        draw.text((W - 64 - (bb[2] - bb[0]), 385), baggage[:34], fill=ink_muted, font=f_date)

        note = str(opt.get("highlight_note", ""))
        if len(note) > 66:
            note = note[:65] + "…"
        draw.text((64, 452), note, fill=ink_muted, font=f_footer)

        draw.line([(64, 540), (W - 64, 540)], fill=(241, 245, 249), width=3)
        cabin = str(opt.get("aircraft_or_cabin", "Economy"))
        draw.text((64, 575), cabin[:48], fill=ink_muted, font=f_footer)
        draw.text((64, 622), f"Option #{idx}  •  Tap button below to book on MakeMyTrip", fill=ink_subtle, font=f_footer)

        brand_str = "Instinct"
        brb = draw.textbbox((0, 0), brand_str, font=f_brand)
        draw.text((W - 64 - (brb[2] - brb[0]), 616), brand_str, fill=ink_dark, font=f_brand)

        out_file = f"flight_card_{user_id}_{idx}.png"
        img.save(out_file, format="PNG")
        image_paths.append(out_file)

    return image_paths


def generate_cab_flashcard_images(user_id: int, search_data: dict) -> list[str]:
    """Renders top 3–4 Cab/Taxi flashcards with Pickup -> Distance/Duration -> Drop and Vehicle Category."""
    options = search_data.get("options", [])[:4]
    travel_date = search_data.get("verified_date_label") or search_data.get("travel_date") or "Upcoming"
    image_paths = []

    W, H = 960, 740
    bg_outer = (241, 245, 249)
    card_bg = (255, 255, 255)
    border_clr = (226, 232, 240)
    ink_dark = (15, 23, 42)
    ink_muted = (100, 116, 139)
    ink_subtle = (148, 163, 184)
    fare_green = (22, 163, 74)
    badge_bg = (15, 23, 42)

    f_num = _load_font(26, bold=True)
    f_header = _load_font(29, bold=True)
    f_fare = _load_rupee_font(32, bold=True)
    f_date = _load_font(22, bold=False)
    f_time = _load_font(42, bold=True)
    f_station = _load_font(23, bold=True)
    f_dur = _load_font(22, bold=False)
    f_tag = _load_font(21, bold=True)
    f_footer = _load_font(22, bold=False)
    f_brand = _load_font(28, bold=True)

    for idx, opt in enumerate(options, start=1):
        img = Image.new("RGB", (W, H), bg_outer)
        draw = ImageDraw.Draw(img)

        pad = 24
        draw.rounded_rectangle([pad, pad, W - pad, H - pad], radius=36, fill=card_bg, outline=border_clr, width=3)

        bx, by, bs = 64, 62, 52
        draw.rounded_rectangle([bx, by, bx + bs, by + bs], radius=14, fill=badge_bg)
        num_str = str(idx)
        nb = draw.textbbox((0, 0), num_str, font=f_num)
        draw.text((bx + (bs - (nb[2] - nb[0])) / 2, by + (bs - (nb[3] - nb[1])) / 2 - 3), num_str, fill=(255, 255, 255), font=f_num)

        title = str(opt.get("provider_and_car", "Outstation Cab"))
        if len(title) > 26:
            title = title[:25] + "…"
        draw.text((134, 70), title, fill=ink_dark, font=f_header)

        price_inr = opt.get("price_inr", 0)
        fare_str = f"₹{price_inr:,}" if price_inr else "Check Live"
        fb = draw.textbbox((0, 0), fare_str, font=f_fare)
        draw.text((W - 64 - (fb[2] - fb[0]), 66), fare_str, fill=fare_green, font=f_fare)

        draw.line([(64, 144), (W - 64, 144)], fill=(241, 245, 249), width=3)

        draw.text((64, 185), f"Pickup • {travel_date}"[:26], fill=ink_muted, font=f_date)
        arr_lbl = "Est. Drop"
        ab = draw.textbbox((0, 0), arr_lbl, font=f_date)
        draw.text((W - 64 - (ab[2] - ab[0]), 185), arr_lbl, fill=ink_muted, font=f_date)

        p_time = str(opt.get("pickup_time", "09:00 AM"))
        d_time = str(opt.get("drop_time", "11:30 AM"))
        draw.text((64, 224), p_time, fill=ink_dark, font=f_time)
        dtb = draw.textbbox((0, 0), d_time, font=f_time)
        draw.text((W - 64 - (dtb[2] - dtb[0]), 224), d_time, fill=ink_dark, font=f_time)

        _draw_dotted_line(draw, 290, W - 290, 250)
        dist = str(opt.get("distance_and_eta", ""))
        db = draw.textbbox((0, 0), dist, font=f_dur)
        draw.text(((W - (db[2] - db[0])) / 2, 290), dist, fill=ink_muted, font=f_dur)

        p_pt = str(opt.get("pickup_point", ""))[:22]
        d_pt = str(opt.get("drop_point", ""))[:22]
        draw.text((64, 290), p_pt, fill=ink_muted, font=f_station)
        dpb = draw.textbbox((0, 0), d_pt, font=f_station)
        draw.text((W - 64 - (dpb[2] - dpb[0]), 290), d_pt, fill=ink_muted, font=f_station)

        tag_text = (opt.get("best_for_tag") or "VERIFIED CAB").upper()
        tb = draw.textbbox((0, 0), tag_text, font=f_tag)
        pill_w = (tb[2] - tb[0]) + 32
        draw.rounded_rectangle([64, 375, 64 + pill_w, 421], radius=12, fill=(254, 243, 199))
        draw.text((80, 385), tag_text, fill=(146, 64, 14), font=f_tag)

        car_cat = str(opt.get("car_category", ""))[:32]
        cb = draw.textbbox((0, 0), car_cat, font=f_date)
        draw.text((W - 64 - (cb[2] - cb[0]), 385), car_cat, fill=ink_muted, font=f_date)

        note = str(opt.get("highlight_note", ""))
        if len(note) > 66:
            note = note[:65] + "…"
        draw.text((64, 452), note, fill=ink_muted, font=f_footer)

        draw.line([(64, 540), (W - 64, 540)], fill=(241, 245, 249), width=3)
        inc = str(opt.get("inclusions", "Fuel & Driver Included"))[:48]
        draw.text((64, 575), inc, fill=ink_muted, font=f_footer)
        draw.text((64, 622), f"Option #{idx}  •  Tap button below to book on MakeMyTrip", fill=ink_subtle, font=f_footer)

        brand_str = "Instinct"
        brb = draw.textbbox((0, 0), brand_str, font=f_brand)
        draw.text((W - 64 - (brb[2] - brb[0]), 616), brand_str, fill=ink_dark, font=f_brand)

        out_file = f"cab_card_{user_id}_{idx}.png"
        img.save(out_file, format="PNG")
        image_paths.append(out_file)

    return image_paths


def generate_hotel_flashcard_images(user_id: int, search_data: dict) -> list[str]:
    """Renders top 3–4 luxury editorial Hotel flashcards with photo banner, vector stars & ₹ price."""
    options = search_data.get("options", [])[:4]
    stay_dates = search_data.get("stay_dates") or "Upcoming Stay"
    nights = search_data.get("nights_count") or 1
    image_paths = []

    W, H = 960, 840
    bg_outer = (241, 245, 249)
    card_bg = (255, 255, 255)
    border_clr = (226, 232, 240)
    ink_dark = (15, 23, 42)
    ink_muted = (100, 116, 139)
    ink_subtle = (148, 163, 184)
    fare_green = (22, 163, 74)
    badge_bg = (15, 23, 42)

    f_num = _load_font(24, bold=True)
    f_hotel_hero = _load_font(34, bold=True)
    f_loc_hero = _load_font(22, bold=False)
    f_price_big = _load_rupee_font(40, bold=True)
    f_per_night = _load_font(23, bold=True)
    f_sub = _load_font(22, bold=False)
    f_rating = _load_font(23, bold=True)
    f_tag = _load_font(20, bold=True)
    f_amen = _load_font(20, bold=True)
    f_footer = _load_font(21, bold=False)
    f_brand = _load_font(28, bold=True)

    for idx, opt in enumerate(options, start=1):
        img = Image.new("RGB", (W, H), bg_outer)
        draw = ImageDraw.Draw(img)

        pad = 24
        draw.rounded_rectangle([pad, pad, W - pad, H - pad], radius=36, fill=card_bg, outline=border_clr, width=3)

        banner_w, banner_h = W - 88, 340
        banner_x, banner_y = 44, 44
        raw_photo = _load_mmt_or_fallback_hotel_photo(opt, banner_w, banner_h, idx)
        scrimmed_photo = _apply_bottom_scrim(raw_photo, scrim_height=165)

        mask = Image.new("L", (banner_w, banner_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, banner_w, banner_h], radius=26, fill=255)
        img.paste(scrimmed_photo, (banner_x, banner_y), mask)

        draw.rounded_rectangle([banner_x + 20, banner_y + 20, banner_x + 68, banner_y + 68], radius=14, fill=badge_bg)
        num_str = str(idx)
        nb = draw.textbbox((0, 0), num_str, font=f_num)
        draw.text(
            (banner_x + 20 + (48 - (nb[2] - nb[0])) / 2, banner_y + 20 + (48 - (nb[3] - nb[1])) / 2 - 2),
            num_str,
            fill=(255, 255, 255),
            font=f_num,
        )

        star_cat = str(opt.get("star_category", "HOTEL")).upper()
        sb = draw.textbbox((0, 0), star_cat, font=f_tag)
        sw = (sb[2] - sb[0]) + 28
        draw.rounded_rectangle([banner_x + banner_w - sw - 20, banner_y + 20, banner_x + banner_w - 20, banner_y + 60], radius=12, fill=(15, 23, 42))
        draw.text((banner_x + banner_w - sw - 6, banner_y + 28), star_cat, fill=(255, 255, 255), font=f_tag)

        hname = str(opt.get("hotel_name", "Hotel"))
        if len(hname) > 32:
            hname = hname[:31] + "…"
        draw.text((banner_x + 24, banner_y + banner_h - 92), hname, fill=(255, 255, 255), font=f_hotel_hero)

        raw_reviews = str(opt.get("review_count", "Verified reviews"))
        if raw_reviews.isdigit():
            raw_reviews = f"{int(raw_reviews):,} reviews"
        loc_line = f"{opt.get('neighborhood', '')}  •  {raw_reviews}"
        draw.text((banner_x + 24, banner_y + banner_h - 46), loc_line[:58], fill=(226, 232, 240), font=f_loc_hero)

        ppn = opt.get("price_per_night_inr", 0)
        price_main = f"₹{ppn:,}" if ppn else "Check Live"
        draw.text((64, 412), price_main, fill=fare_green, font=f_price_big)
        pmb = draw.textbbox((0, 0), price_main, font=f_price_big)
        draw.text((64 + (pmb[2] - pmb[0]) + 10, 428), "/ night", fill=ink_muted, font=f_per_night)

        total_est = str(opt.get("total_stay_estimate") or f"₹{ppn * nights:,} total for {nights} night(s)")
        if total_est.startswith("INR "):
            total_est = "₹" + total_est[4:]
        draw.text((64, 470), total_est[:54], fill=ink_muted, font=f_sub)

        score_clean = str(opt.get("rating_score", "4.5")).replace("/5", "").strip()
        rb = draw.textbbox((0, 0), score_clean, font=f_rating)
        rw = (rb[2] - rb[0]) + 56
        rx1 = W - 64 - rw
        draw.rounded_rectangle([rx1, 412, W - 64, 456], radius=12, fill=(220, 252, 231))
        _draw_star(draw, rx1 + 22, 434, outer_r=11, fill=(22, 163, 74))
        draw.text((rx1 + 40, 421), score_clean, fill=(22, 101, 52), font=f_rating)

        tag_text = (opt.get("best_for_tag") or "TOP STAY").upper()
        tb = draw.textbbox((0, 0), tag_text, font=f_tag)
        tw = (tb[2] - tb[0]) + 28
        draw.rounded_rectangle([W - 64 - tw, 468, W - 64, 506], radius=10, fill=(243, 232, 255))
        draw.text((W - 64 - tw + 14, 476), tag_text, fill=(107, 33, 168), font=f_tag)

        draw.line([(64, 526), (W - 64, 526)], fill=(241, 245, 249), width=3)

        room_txt = str(opt.get("room_type", "Deluxe Room • King Bed"))
        draw.text((64, 548), room_txt[:56], fill=ink_dark, font=f_sub)

        amenities = opt.get("amenities", ["Free Wi-Fi", "Breakfast", "Pool"])[:4]
        ax = 64
        for am in amenities:
            am_str = str(am)[:18]
            ab = draw.textbbox((0, 0), am_str, font=f_amen)
            aw = (ab[2] - ab[0]) + 26
            if ax + aw > W - 64:
                break
            draw.rounded_rectangle([ax, 594, ax + aw, 634], radius=10, fill=(241, 245, 249))
            draw.text((ax + 13, 602), am_str, fill=ink_dark, font=f_amen)
            ax += aw + 12

        draw.line([(64, 666), (W - 64, 666)], fill=(241, 245, 249), width=3)
        cancel_txt = str(opt.get("cancellation_policy", "Free Cancellation Available"))
        draw.text((64, 692), f"✓ {cancel_txt}"[:48], fill=fare_green, font=f_footer)
        draw.text((64, 734), f"Option #{idx}  •  Tap button below to book on MakeMyTrip", fill=ink_subtle, font=f_footer)

        brand_str = "Instinct"
        brb = draw.textbbox((0, 0), brand_str, font=f_brand)
        draw.text((W - 64 - (brb[2] - brb[0]), 728), brand_str, fill=ink_dark, font=f_brand)

        out_file = f"hotel_card_{user_id}_{idx}.png"
        img.save(out_file, format="PNG")
        image_paths.append(out_file)

    return image_paths


def generate_bus_flashcard_images(user_id: int, search_data: dict) -> list[str]:
    """Renders top 3–4 MakeMyTrip Bus flashcards."""
    options = search_data.get("options", [])[:4]
    travel_date = search_data.get("travel_date") or "Upcoming"
    image_paths = []

    W, H = 960, 740
    bg_outer, card_bg, border_clr = (241, 245, 249), (255, 255, 255), (226, 232, 240)
    ink_dark, ink_muted, ink_subtle, fare_green = (15, 23, 42), (100, 116, 139), (148, 163, 184), (22, 163, 74)

    f_num = _load_font(26, bold=True)
    f_header = _load_font(29, bold=True)
    f_fare = _load_rupee_font(32, bold=True)
    f_date = _load_font(22, bold=False)
    f_time = _load_font(44, bold=True)
    f_station = _load_font(23, bold=True)
    f_tag = _load_font(21, bold=True)
    f_footer = _load_font(22, bold=False)
    f_brand = _load_font(28, bold=True)

    for idx, opt in enumerate(options, start=1):
        img = Image.new("RGB", (W, H), bg_outer)
        draw = ImageDraw.Draw(img)
        draw.rounded_rectangle([24, 24, W - 24, H - 24], radius=36, fill=card_bg, outline=border_clr, width=3)

        draw.rounded_rectangle([64, 62, 116, 114], radius=14, fill=ink_dark)
        nb = draw.textbbox((0, 0), str(idx), font=f_num)
        draw.text((64 + (52 - (nb[2] - nb[0])) / 2, 62 + (52 - (nb[3] - nb[1])) / 2 - 3), str(idx), fill=(255, 255, 255), font=f_num)

        title = str(opt.get("operator_name", "MakeMyTrip Bus"))[:26]
        draw.text((134, 70), title, fill=ink_dark, font=f_header)

        price_inr = opt.get("price_inr", 0)
        fare_str = f"₹{price_inr:,}" if price_inr else "Check Live"
        fb = draw.textbbox((0, 0), fare_str, font=f_fare)
        draw.text((W - 64 - (fb[2] - fb[0]), 66), fare_str, fill=fare_green, font=f_fare)

        draw.line([(64, 144), (W - 64, 144)], fill=(241, 245, 249), width=3)
        draw.text((64, 185), travel_date, fill=ink_muted, font=f_date)
        draw.text((64, 224), str(opt.get("departure_time", "--:--")), fill=ink_dark, font=f_time)

        arr_t = str(opt.get("arrival_time", "--:--"))
        atb = draw.textbbox((0, 0), arr_t, font=f_time)
        draw.text((W - 64 - (atb[2] - atb[0]), 224), arr_t, fill=ink_dark, font=f_time)

        _draw_dotted_line(draw, 255, W - 255, 248)
        dur = str(opt.get("duration", "Direct"))
        db = draw.textbbox((0, 0), dur, font=f_date)
        draw.text(((W - (db[2] - db[0])) / 2, 200), dur, fill=ink_muted, font=f_date)

        draw.text((64, 292), str(opt.get("origin_city", ""))[:22], fill=ink_muted, font=f_station)
        dst = str(opt.get("dest_city", ""))[:22]
        dsb = draw.textbbox((0, 0), dst, font=f_station)
        draw.text((W - 64 - (dsb[2] - dsb[0]), 292), dst, fill=ink_muted, font=f_station)

        tag_text = str(opt.get("best_for_tag", "LIVE MMT BUS")).upper()
        tb = draw.textbbox((0, 0), tag_text, font=f_tag)
        draw.rounded_rectangle([64, 375, 96 + (tb[2] - tb[0]), 421], radius=12, fill=(220, 252, 231))
        draw.text((80, 385), tag_text, fill=(22, 101, 52), font=f_tag)

        seats = str(opt.get("seats_left", "Seats Available"))[:28]
        sb = draw.textbbox((0, 0), seats, font=f_date)
        draw.text((W - 64 - (sb[2] - sb[0]), 385), seats, fill=ink_muted, font=f_date)

        draw.text((64, 452), str(opt.get("bus_type", "AC Sleeper / Seater"))[:58], fill=ink_muted, font=f_footer)
        draw.line([(64, 540), (W - 64, 540)], fill=(241, 245, 249), width=3)
        draw.text((64, 622), f"Option #{idx}  •  Tap button below to book on MakeMyTrip", fill=ink_subtle, font=f_footer)

        brb = draw.textbbox((0, 0), "Instinct", font=f_brand)
        draw.text((W - 64 - (brb[2] - brb[0]), 616), "Instinct", fill=ink_dark, font=f_brand)

        out_file = f"bus_card_{user_id}_{idx}.png"
        img.save(out_file, format="PNG")
        image_paths.append(out_file)

    return image_paths