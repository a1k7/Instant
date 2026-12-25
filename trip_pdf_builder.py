import os
import re
import html
import json
import asyncio
from datetime import datetime
from playwright.async_api import async_playwright

from hotel_enricher import (
    enrich_trip_real_data,
    fetch_unsplash_photo,
    fetch_wikimedia_hotel_photo,
    _ddgs_images_sync,
)


async def fetch_real_hotel_or_place_photo(
    query: str, fallback_query: str = "mountain hotel exterior", city: str = ""
) -> str:
    """Backward-compatible photo fetcher preferring real web/Wikimedia photos before Unsplash."""
    imgs = await asyncio.to_thread(_ddgs_images_sync, query, city, 1)
    if imgs:
        return imgs[0]
    wm = await fetch_wikimedia_hotel_photo(query, city)
    if wm:
        return wm
    uns = await fetch_unsplash_photo(query)
    if uns:
        return uns
    return await fetch_unsplash_photo(fallback_query)


async def enrich_hotel_photos(
    proposal: dict,
    checkin_iso: str = "",
    checkout_iso: str = "",
    adults: int = 1,
    use_mmt_playwright: bool = True,
) -> dict:
    """
    Backward-compatible entry point upgraded to fetch:
      - Destination cover photo (Unsplash)
      - Real hotel photos + actual reviews + live prices (MMT -> DDGS -> Wikimedia -> Unsplash fallback)
      - Verified OpenStreetMap street addresses, coordinates & attraction distances
    """
    return await enrich_trip_real_data(
        proposal,
        checkin_iso=checkin_iso,
        checkout_iso=checkout_iso,
        adults=adults,
        use_mmt_playwright=use_mmt_playwright,
    )


def _infer_mode(opt: dict) -> str:
    raw = str(opt.get("mode") or opt.get("vertical") or "").lower().strip()
    if raw in ("flight", "flights", "air"):
        return "flight"
    if raw in ("train", "trains", "rail", "railways"):
        return "train"
    if raw in ("bus", "buses"):
        return "bus"
    if raw in ("cab", "cabs", "taxi"):
        return "cab"
    if raw in ("hotel", "hotels", "stay"):
        return "hotel"
    txt = f"{opt.get('category','')} {opt.get('title','')} {opt.get('subtitle','')}".lower()
    if any(w in txt for w in ("indigo", "air india", "akasa", "spicejet", "vistara", "flight", "non-stop", "del airport", "ixc", "bho")):
        return "flight"
    if any(w in txt for w in ("express", "shatabdi", "vande bharat", "rajdhani", "train", "ndls", "bpl", "klk", "irctc", "3a", "2a", "sl", "cc")):
        return "train"
    return "train"


def normalize_trip_options(proposal: dict) -> dict[str, list[dict]]:
    """
    Groups options into multi-mode buckets while staying 100% compatible with legacy flat categories:
      - outbound_flight, outbound_train
      - return_flight, return_train
      - hotel, local_cab
    """
    buckets: dict[str, list[dict]] = {
        "outbound_flight": [],
        "outbound_train": [],
        "return_flight": [],
        "return_train": [],
        "hotel": [],
        "local_cab": [],
    }
    for o in proposal.get("options", []):
        cat = str(o.get("category") or "").lower().strip()
        if cat in buckets:
            buckets[cat].append(o)
        elif cat == "outbound":
            m = _infer_mode(o)
            buckets["outbound_flight" if m == "flight" else "outbound_train"].append(o)
        elif cat == "return":
            m = _infer_mode(o)
            buckets["return_flight" if m == "flight" else "return_train"].append(o)
        elif cat in ("stay", "stays", "hotels"):
            buckets["hotel"].append(o)
        elif cat in ("cab", "cabs", "transfer", "transfers", "local_transport"):
            buckets["local_cab"].append(o)
    return buckets


def _parse_num_price(o: dict) -> float:
    raw = o.get("numeric_price")
    if raw is None:
        m = re.search(r"([0-9][0-9,]{1,7})", str(o.get("price_label") or ""))
        return float(m.group(1).replace(",", "")) if m else 0.0
    try:
        return float(str(raw).replace(",", "").strip() or 0)
    except ValueError:
        return 0.0


def _trip_nights(proposal: dict) -> int:
    ci = proposal.get("checkin_iso") or ""
    co = proposal.get("checkout_iso") or ""
    try:
        if ci and co:
            diff = (datetime.strptime(co, "%Y-%m-%d") - datetime.strptime(ci, "%Y-%m-%d")).days
            if diff > 0:
                return diff
    except ValueError:
        pass
    days = proposal.get("daily_itinerary") or []
    return max(1, len(days) - 1) if len(days) > 1 else 1


async def _html_to_pdf_async(html_str: str, out_path: str, wait_for_maps: bool = True) -> str:
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, channel="chrome")
        try:
            ctx = await browser.new_context(
                viewport={"width": 1240, "height": 1754},
                locale="en-IN",
                user_agent=os.getenv(
                    "OSM_USER_AGENT",
                    "InstinctIndiaTripPlanner/1.0 (https://github.com/your-org/instinct-india; contact@example.com)",
                ),
            )
            page = await ctx.new_page()
            try:
                await page.set_content(html_str, wait_until="networkidle", timeout=25000)
            except Exception:
                await page.set_content(html_str, wait_until="load", timeout=20000)
            if wait_for_maps:
                # Allow Leaflet OSM tiles to settle without hanging indefinitely
                try:
                    await page.wait_for_function(
                        """() => {
                            const maps = document.querySelectorAll('.pdf-osm-map');
                            if (!maps.length) return true;
                            return Array.from(maps).every(m => m.querySelectorAll('img.leaflet-tile-loaded').length >= 1);
                        }""",
                        timeout=10000,
                    )
                except Exception:
                    pass
            await page.wait_for_timeout(900)
            await page.pdf(
                path=out_path,
                format="A4",
                print_background=True,
                display_header_footer=True,
                header_template='<div style="font-size:8px;width:100%;text-align:right;padding:0 12mm;color:#6b7280;font-family:sans-serif;">INSTINCT INDIA • PERSONALIZED TRAVEL DOSSIER</div>',
                footer_template='<div style="font-size:8px;width:100%;display:flex;justify-content:space-between;padding:0 12mm;color:#6b7280;font-family:sans-serif;"><span>Map data © OpenStreetMap contributors</span><span>Page <span class="pageNumber"></span> of <span class="totalPages"></span></span></div>',
                margin={"top": "14mm", "bottom": "14mm", "left": "11mm", "right": "11mm"},
            )
        finally:
            await browser.close()
    return out_path


def _run_sync(coro):
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            return pool.submit(asyncio.run, coro).result()
    return asyncio.run(coro)


def _render_web_option_card(o: dict, logical_cat: str, btn_label: str, is_sel: bool) -> str:
    oid = str(o.get("id", ""))
    title = str(o.get("title", ""))
    sub = str(o.get("subtitle", ""))
    price = str(o.get("price_label", ""))
    highlights = " • ".join(str(x) for x in o.get("highlights", []))
    policy = str(o.get("policy", ""))
    photo_html = ""
    review_html = ""
    addr_html = ""
    map_btn_html = ""

    if logical_cat == "hotel":
        purl = str(o.get("photo_url", ""))
        psrc = str(o.get("photo_source", ""))
        if purl.startswith("http"):
            badge = f'<span class="photo-src">{html.escape(psrc)}</span>' if psrc else ""
            photo_html = (
                f'<div class="hotel-photo">'
                f'<img src="{html.escape(purl, quote=True)}" alt="{html.escape(title, quote=True)}" loading="lazy" />'
                f'{badge}</div>'
            )

        rating = o.get("rating")
        rcount = o.get("review_count")
        rsrc = o.get("rating_source") or o.get("review_source") or ""
        real_revs = o.get("real_reviews") or []
        if rating:
            cnt_txt = f" ({html.escape(str(rcount))} reviews)" if rcount else ""
            src_txt = f" • {html.escape(str(rsrc))}" if rsrc else ""
            snippet = real_revs[0]["text"] if real_revs else str(o.get("review_snippet") or "")
            rev_body = f'<div class="review-text">“{html.escape(snippet)}”</div>' if snippet else ""
            review_html = (
                f'<div class="review-box">'
                f'<span class="star-pill">★ {html.escape(str(rating))}{cnt_txt}{src_txt}</span>'
                f'{rev_body}</div>'
            )
        else:
            review_html = '<div class="review-box muted-sm">Live reviews unavailable during fetch — verify latest ratings on booking page.</div>'

        address = str(o.get("address") or "").strip()
        osm_url = str(o.get("osm_url") or "").strip()
        if address or osm_url:
            link_part = (
                f' <a href="{html.escape(osm_url, quote=True)}" target="_blank" rel="noopener" class="osm-link">OpenStreetMap ↗</a>'
                if osm_url else ""
            )
            addr_html = f'<div class="meta-line"><strong>Address:</strong> {html.escape(address)}{link_part}</div>'

        lat = o.get("lat")
        lng = o.get("lng")
        if lat and lng:
            oid_js = html.escape(json.dumps(oid), quote=True)
            title_js = html.escape(json.dumps(title), quote=True)
            map_btn_html = (
                f'<button type="button" class="btn-map" '
                f'onclick="focusHotelOnMap({oid_js}, {float(lat)}, {float(lng)}, {title_js})">'
                f'📍 Map & Distances</button>'
            )

    oid_attr = html.escape(oid, quote=True)
    oid_js = html.escape(json.dumps(oid), quote=True)
    cat_js = html.escape(json.dumps(logical_cat), quote=True)
    num_price = _parse_num_price(o)

    return (
        f'<div class="option-card{" selected" if is_sel else ""}" id="card-{oid_attr}" '
        f'data-cat="{html.escape(logical_cat, quote=True)}" data-oid="{oid_attr}" data-price="{num_price}">'
        f'{photo_html}'
        f'<div class="card-body">'
        f'<div class="card-head">'
        f'<div><div class="opt-title">{html.escape(title)}</div>'
        f'<div class="opt-sub">{html.escape(sub)}</div></div>'
        f'<div class="opt-price">{html.escape(price)}</div>'
        f'</div>'
        f'{review_html}'
        f'{addr_html}'
        f'{f"<div class=\"meta-line\"><strong>Highlights:</strong> {html.escape(highlights)}</div>" if highlights else ""}'
        f'{f"<div class=\"meta-line\"><strong>Policy:</strong> {html.escape(policy)}</div>" if policy else ""}'
        f'<div class="card-actions">'
        f'<button type="button" class="btn-select" onclick="selectOption({cat_js}, {oid_js})">{html.escape(btn_label)}</button>'
        f'{map_btn_html}'
        f'</div></div></div>'
    )


def render_interactive_trip_html(
    trip_id: str,
    proposal: dict,
    selected_ids: list[str] | None = None,
) -> str:
    """Interactive trip selector supporting Mixed Transport (e.g. Flight Out + Train Back)."""
    buckets = normalize_trip_options(proposal)
    attractions = proposal.get("attractions_map", [])
    hotels = buckets["hotel"]
    nights = _trip_nights(proposal)

    saved_set = set(selected_ids or [])

    def _default_mode(flight_list: list[dict], train_list: list[dict], pref_key: str) -> str:
        pref = str(proposal.get(pref_key) or "").lower()
        if any(o.get("id") in saved_set for o in flight_list):
            return "flight"
        if any(o.get("id") in saved_set for o in train_list):
            return "train"
        if pref == "flight" and flight_list:
            return "flight"
        if pref == "train" and train_list:
            return "train"
        return "train" if train_list else "flight"

    out_mode = _default_mode(buckets["outbound_flight"], buckets["outbound_train"], "outbound_mode_pref")
    ret_mode = _default_mode(buckets["return_flight"], buckets["return_train"], "return_mode_pref")

    def _pick_default(pool: list[dict]) -> str | None:
        hit = next((o["id"] for o in pool if o.get("id") in saved_set), None)
        return hit or (pool[0]["id"] if pool else None)

    preselected: dict[str, str] = {}
    out_pool = buckets[f"outbound_{out_mode}"] or buckets["outbound_train"] or buckets["outbound_flight"]
    ret_pool = buckets[f"return_{ret_mode}"] or buckets["return_train"] or buckets["return_flight"]
    for cat, pool in (
        ("outbound", out_pool),
        ("hotel", hotels),
        ("local_cab", buckets["local_cab"]),
        ("return", ret_pool),
    ):
        oid = _pick_default(pool)
        if oid:
            preselected[cat] = oid

    def _cards(items: list[dict], logical_cat: str, btn_label: str) -> str:
        if not items:
            return '<p class="muted">No options listed for this mode yet.</p>'
        return "".join(
            _render_web_option_card(o, logical_cat, btn_label, preselected.get(logical_cat) == o.get("id"))
            for o in items
        )

    days_html = ""
    for d in proposal.get("daily_itinerary", []):
        acts = ""
        for a in d.get("activities", []):
            cost = f' <span class="cost-pill">{html.escape(str(a.get("cost_inr","")))}</span>' if a.get("cost_inr") else ""
            tip = f'<div class="act-tip">Tip: {html.escape(str(a.get("tip","")))}</div>' if a.get("tip") else ""
            acts += f'<li><strong>{html.escape(str(a.get("time","")))}:</strong> {html.escape(str(a.get("activity","")))}{cost}{tip}</li>'
        days_html += (
            f'<div class="day-card">'
            f'<div class="day-title">Day {html.escape(str(d.get("day_num","")))}: {html.escape(str(d.get("theme","")))}</div>'
            f'<ul>{acts}</ul></div>'
        )

    weather_html = "".join(
        f'<div class="weather-row"><strong>{html.escape(str(w.get("place","")))}</strong>'
        f'<span>{html.escape(str(w.get("temp","")))}</span>'
        f'<small>{html.escape(str(w.get("advice","")))}</small></div>'
        for w in proposal.get("weather_summary", [])
    )

    hotels_json = json.dumps([
        {
            "id": h.get("id"),
            "title": h.get("title"),
            "address": h.get("address", ""),
            "lat": h.get("lat"),
            "lng": h.get("lng"),
            "osm_url": h.get("osm_url", ""),
        }
        for h in hotels if h.get("lat") and h.get("lng")
    ])

    tpl = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1.0"/>
<meta name="referrer" content="strict-origin-when-cross-origin"/>
<title>__TITLE__</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  :root { --bg:#faf8f2; --card:#ffffff; --border:#e2ddd2; --accent:#1b4332; --accent2:#b45309; --text:#1c1917; --muted:#57534e; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; background:var(--bg); color:var(--text); padding-bottom:125px; }
  .wrap { max-width:1020px; margin:0 auto; padding:26px 16px; }
  .eyebrow { text-align:center; color:var(--accent2); letter-spacing:.12em; text-transform:uppercase; font-size:11px; font-weight:700; }
  h1 { font-family:Georgia,serif; font-size:34px; font-weight:400; text-align:center; margin:6px 0 8px; }
  h2 { font-family:Georgia,serif; font-size:22px; font-weight:400; margin:30px 0 12px; border-bottom:1px solid var(--border); padding-bottom:6px; }
  .overview { color:#44403c; line-height:1.65; font-size:15px; max-width:780px; margin:0 auto 20px; text-align:center; }
  .mode-bar { display:flex; flex-wrap:wrap; gap:10px; justify-content:space-between; align-items:center; margin-bottom:12px; }
  .tab-group { display:inline-flex; background:#efebe2; border-radius:999px; padding:4px; gap:4px; }
  .tab-btn { border:none; background:transparent; padding:7px 14px; border-radius:999px; font-weight:600; font-size:13px; cursor:pointer; color:#44403c; }
  .tab-btn.active { background:var(--accent); color:#fff; }
  .mode-pane { display:none; }
  .mode-pane.active { display:grid; grid-template-columns:repeat(auto-fill, minmax(290px, 1fr)); gap:14px; }
  .grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(290px, 1fr)); gap:14px; }
  .option-card { background:var(--card); border:1.5px solid var(--border); border-radius:12px; overflow:hidden; transition:transform .15s, border-color .15s; }
  .option-card:hover { transform:translateY(-2px); border-color:#a8a29e; }
  .option-card.selected { border-color:var(--accent); box-shadow:0 0 0 2px #1b433224; }
  .hotel-photo { position:relative; }
  .hotel-photo img { width:100%; height:180px; object-fit:cover; display:block; background:#e7e5e4; }
  .photo-src { position:absolute; bottom:8px; right:8px; background:#000000aa; color:#fff; font-size:10px; padding:2px 7px; border-radius:999px; }
  .card-body { padding:14px; }
  .card-head { display:flex; justify-content:space-between; gap:10px; align-items:flex-start; }
  .opt-title { font-weight:700; font-size:15px; }
  .opt-sub { font-size:12.5px; color:var(--muted); margin-top:2px; }
  .opt-price { font-weight:700; color:var(--accent); font-size:14px; white-space:nowrap; }
  .review-box { margin:10px 0; background:#f5f2eb; border-radius:8px; padding:8px 10px; }
  .star-pill { color:#166534; font-weight:700; font-size:12px; display:inline-block; }
  .review-text { font-size:12px; color:#44403c; margin-top:4px; font-style:italic; line-height:1.45; }
  .muted-sm, .muted { color:var(--muted); font-size:12px; }
  .meta-line { font-size:12.5px; color:#44403c; margin-top:6px; line-height:1.45; }
  .osm-link { color:#0369a1; font-weight:600; text-decoration:none; }
  .card-actions { display:flex; gap:8px; margin-top:12px; flex-wrap:wrap; }
  .btn-select { flex:1; background:#f5f2eb; color:#1c1917; border:1px solid #d6d3d1; padding:8px 12px; border-radius:8px; font-weight:600; cursor:pointer; }
  .option-card.selected .btn-select { background:var(--accent); color:#fff; border-color:var(--accent); }
  .btn-map { background:#eff6ff; color:#1e40af; border:1px solid #bfdbfe; padding:8px 11px; border-radius:8px; font-weight:600; cursor:pointer; font-size:12.5px; }
  #map-panel { background:var(--card); border:1px solid var(--border); border-radius:14px; overflow:hidden; margin-top:18px; }
  #trip-map { width:100%; height:390px; }
  .map-head { padding:11px 16px; display:flex; justify-content:space-between; align-items:center; border-bottom:1px solid var(--border); }
  #distance-list { display:grid; grid-template-columns:repeat(auto-fill, minmax(220px, 1fr)); gap:8px; padding:12px 16px; background:#faf8f2; }
  .dist-item { background:#fff; border:1px solid var(--border); border-radius:8px; padding:8px 10px; font-size:12.5px; }
  .dist-km { color:var(--accent); font-weight:700; }
  .day-card { background:var(--card); border:1px solid var(--border); border-radius:10px; padding:14px 18px; margin-bottom:12px; }
  .day-title { font-family:Georgia,serif; font-size:17px; margin-bottom:8px; color:var(--accent); }
  .day-card ul { margin:0; padding-left:18px; font-size:13.5px; color:#292524; line-height:1.55; }
  .cost-pill { background:#fef3c7; color:#92400e; font-size:11px; font-weight:700; padding:1px 6px; border-radius:6px; }
  .act-tip { font-size:12px; color:#57534e; margin-top:2px; }
  .weather-row { display:flex; justify-content:space-between; gap:10px; padding:8px 0; border-bottom:1px solid var(--border); font-size:13.5px; }
  .sticky-bar { position:fixed; bottom:0; left:0; right:0; background:#ffffffee; backdrop-filter:blur(8px); border-top:1px solid var(--border); padding:10px 16px; text-align:center; z-index:999; }
  #combo-summary { font-size:12.5px; color:#44403c; margin-bottom:6px; font-weight:600; }
  .btn-finalize { background:var(--accent); color:#fff; border:none; border-radius:999px; padding:12px 28px; font-size:15px; font-weight:700; cursor:pointer; width:100%; max-width:560px; }
  #fin-status { font-size:12.5px; margin-top:5px; color:#166534; }
</style>
</head>
<body>
<div class="wrap">
  <div class="eyebrow">Instinct India • Verified Travel Dossier</div>
  <h1>__TITLE__</h1>
  <p class="overview">__OVERVIEW__</p>

  <div class="mode-bar">
    <h2 style="margin:0;border:none;padding:0;">1. Outbound Transport</h2>
    <div class="tab-group">
      <button type="button" class="tab-btn __OUT_FLIGHT_ACTIVE__" id="btn-out-flight" onclick="switchMode('outbound','flight')">✈ Flights (__OUT_F_CNT__)</button>
      <button type="button" class="tab-btn __OUT_TRAIN_ACTIVE__" id="btn-out-train" onclick="switchMode('outbound','train')">🚆 Trains (__OUT_T_CNT__)</button>
    </div>
  </div>
  <div class="mode-pane __OUT_FLIGHT_ACTIVE__" id="pane-outbound-flight">__OUT_FLIGHTS__</div>
  <div class="mode-pane __OUT_TRAIN_ACTIVE__" id="pane-outbound-train">__OUT_TRAINS__</div>

  <h2>2. Curated Stays & Hotels (Real Photos, Reviews & OpenStreetMap)</h2>
  <div class="grid">__HOTELS__</div>

  <div id="map-panel">
    <div class="map-head">
      <strong id="map-title">📍 OpenStreetMap Location & Distances</strong>
      <small style="color:var(--muted);">© OpenStreetMap contributors</small>
    </div>
    <div id="trip-map"></div>
    <div id="distance-list"></div>
  </div>

  <h2>3. Local Cabs & Sightseeing Transfers</h2>
  <div class="grid">__CABS__</div>

  <div class="mode-bar" style="margin-top:28px;">
    <h2 style="margin:0;border:none;padding:0;">4. Return Transport (Mixed Mode Supported)</h2>
    <div class="tab-group">
      <button type="button" class="tab-btn __RET_TRAIN_ACTIVE__" id="btn-ret-train" onclick="switchMode('return','train')">🚆 Trains (__RET_T_CNT__)</button>
      <button type="button" class="tab-btn __RET_FLIGHT_ACTIVE__" id="btn-ret-flight" onclick="switchMode('return','flight')">✈ Flights (__RET_F_CNT__)</button>
    </div>
  </div>
  <div class="mode-pane __RET_TRAIN_ACTIVE__" id="pane-return-train">__RET_TRAINS__</div>
  <div class="mode-pane __RET_FLIGHT_ACTIVE__" id="pane-return-flight">__RET_FLIGHTS__</div>

  <h2>Detailed Day-by-Day Plan</h2>
  __DAYS__

  <h2>Weather & Packing</h2>
  __WEATHER__
</div>

<div class="sticky-bar">
  <div id="combo-summary">Calculating selected combo...</div>
  <button id="fin-btn" class="btn-finalize" onclick="finalizeTrip()">Finalize & Auto-Fill All 4 Booking Tabs in Telegram →</button>
  <div id="fin-status"></div>
</div>

<script>
const TID = __TID_JSON__;
const NIGHTS = __NIGHTS_JSON__;
const ATTRACTIONS = __ATTRACTIONS_JSON__;
const HOTELS = __HOTELS_JSON__;
const selected = __SELECTED_JSON__;
const modes = { outbound: __OUT_MODE_JSON__, return: __RET_MODE_JSON__ };

function updateComboSummary() {
  let total = 0;
  Object.entries(selected).forEach(([cat, oid]) => {
    const el = document.getElementById('card-' + oid);
    if (!el) return;
    const p = parseFloat(el.dataset.price || '0') || 0;
    total += (cat === 'hotel' && p > 0) ? p * NIGHTS : p;
  });
  const el = document.getElementById('combo-summary');
  if (el) {
    el.textContent = `Combo: ${modes.outbound.toUpperCase()} Out • Hotel (${NIGHTS}N) • Cab • ${modes.return.toUpperCase()} Back — Est. ₹${Math.round(total).toLocaleString('en-IN')}`;
  }
}

function switchMode(leg, mode) {
  modes[leg] = mode;
  ['flight', 'train'].forEach(m => {
    const pane = document.getElementById(`pane-${leg}-${m}`);
    const btn = document.getElementById(`btn-${leg === 'outbound' ? 'out' : 'ret'}-${m}`);
    if (pane) pane.classList.toggle('active', m === mode);
    if (btn) btn.classList.toggle('active', m === mode);
  });
  const activePane = document.getElementById(`pane-${leg}-${mode}`);
  const firstCard = activePane ? activePane.querySelector('.option-card') : null;
  if (firstCard && firstCard.dataset.oid) {
    selectOption(leg, firstCard.dataset.oid);
  }
  updateComboSummary();
}

function selectOption(cat, oid) {
  document.querySelectorAll(`.option-card[data-cat="${cat}"]`).forEach(el => el.classList.remove('selected'));
  const card = document.getElementById('card-' + oid);
  if (card) card.classList.add('selected');
  selected[cat] = oid;
  updateComboSummary();
  fetch(`/trip/api/toggle?tid=${encodeURIComponent(TID)}&oid=${encodeURIComponent(oid)}`, { method: 'POST' }).catch(() => {});
}

let map, activeLayers;
try {
  map = L.map('trip-map', { zoomControl: true }).setView(
    HOTELS.length ? [HOTELS[0].lat, HOTELS[0].lng] : [31.1048, 77.1734], 13
  );
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
    referrerPolicy: 'strict-origin-when-cross-origin',
    maxZoom: 19
  }).addTo(map);
  activeLayers = L.layerGroup().addTo(map);
  setTimeout(() => map.invalidateSize(), 300);
} catch (err) {
  document.getElementById('trip-map').innerHTML = '<div style="padding:20px;color:#b91c1c;">Map error: ' + err.message + '</div>';
}

function haversineKm(a, b, c, d) {
  const R = 6371, dLat = (c - a) * Math.PI / 180, dLon = (d - b) * Math.PI / 180;
  const x = Math.sin(dLat/2)**2 + Math.cos(a*Math.PI/180)*Math.cos(c*Math.PI/180)*Math.sin(dLon/2)**2;
  return R * 2 * Math.atan2(Math.sqrt(x), Math.sqrt(1 - x));
}

function focusHotelOnMap(oid, hLat, hLng, hTitle) {
  selectOption('hotel', oid);
  document.getElementById('map-panel').scrollIntoView({ behavior: 'smooth', block: 'center' });
  const hMeta = HOTELS.find(h => h.id === oid) || {};
  document.getElementById('map-title').textContent = `📍 ${hTitle}` + (hMeta.address ? ` — ${hMeta.address}` : '');
  if (!map || !hLat || !hLng) return;
  activeLayers.clearLayers();
  const osmLink = hMeta.osm_url ? `<br/><a href="${hMeta.osm_url}" target="_blank">Open in OpenStreetMap ↗</a>` : '';
  L.marker([hLat, hLng]).addTo(activeLayers).bindPopup(`<b>${hTitle}</b><br/>${hMeta.address || ''}${osmLink}`).openPopup();

  const listEl = document.getElementById('distance-list');
  listEl.innerHTML = '';
  ATTRACTIONS.filter(a => a.lat && a.lng)
    .map(a => ({ ...a, dist: haversineKm(hLat, hLng, a.lat, a.lng) * 1.35 }))
    .sort((a, b) => a.dist - b.dist)
    .forEach(a => {
      const mins = Math.max(5, Math.round((a.dist / 26) * 60));
      L.circleMarker([a.lat, a.lng], { radius: 6, color: '#b45309', fillColor: '#d97706', fillOpacity: 0.9 })
        .addTo(activeLayers).bindPopup(`<b>${a.name}</b><br/>Day ${a.day_num} • ~${a.dist.toFixed(1)} km`);
      L.polyline([[hLat, hLng], [a.lat, a.lng]], { color: '#1b4332', weight: 2, dashArray: '5,7' }).addTo(activeLayers);
      const d = document.createElement('div');
      d.className = 'dist-item';
      d.innerHTML = `<strong>${a.name}</strong><span class="dist-km">~${a.dist.toFixed(1)} km</span> • ${mins} min (Day ${a.day_num})`;
      listEl.appendChild(d);
    });
  map.invalidateSize();
  map.flyTo([hLat, hLng], 13, { duration: 0.9 });
}

updateComboSummary();
if (HOTELS.length) {
  focusHotelOnMap(HOTELS[0].id, HOTELS[0].lat, HOTELS[0].lng, HOTELS[0].title);
}

async function finalizeTrip() {
  const btn = document.getElementById('fin-btn');
  const statusEl = document.getElementById('fin-status');
  const ids = Object.values(selected);
  btn.disabled = true;
  btn.textContent = 'Locking all 4 segments & opening MakeMyTrip tabs...';
  try {
    const res = await fetch('/trip/finalize', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        tid: TID,
        selected_ids: ids,
        outbound_mode: modes.outbound,
        return_mode: modes.return
      })
    });
    if (res.ok) {
      btn.textContent = '✓ Locked! Open Telegram →';
      btn.disabled = false;
      btn.onclick = () => { window.location.href = 'tg://resolve'; };
      statusEl.innerHTML = 'Sent to Telegram! Tap <a href="tg://resolve" style="color:#166534;">here</a> to jump back.';
    } else {
      statusEl.style.color = '#b91c1c';
      statusEl.textContent = 'Error ' + res.status + ': ' + (await res.text()).slice(0, 120);
      btn.disabled = false;
    }
  } catch (err) {
    statusEl.style.color = '#b91c1c';
    statusEl.textContent = 'Network error: ' + err.message;
    btn.disabled = false;
  }
}
</script>
</body>
</html>"""

    replacements = {
        "__TITLE__": html.escape(str(proposal.get("trip_title", "Trip Dossier"))),
        "__OVERVIEW__": html.escape(str(proposal.get("overview_paragraph", ""))),
        "__OUT_FLIGHT_ACTIVE__": "active" if out_mode == "flight" else "",
        "__OUT_TRAIN_ACTIVE__": "active" if out_mode == "train" else "",
        "__RET_FLIGHT_ACTIVE__": "active" if ret_mode == "flight" else "",
        "__RET_TRAIN_ACTIVE__": "active" if ret_mode == "train" else "",
        "__OUT_F_CNT__": str(len(buckets["outbound_flight"])),
        "__OUT_T_CNT__": str(len(buckets["outbound_train"])),
        "__RET_F_CNT__": str(len(buckets["return_flight"])),
        "__RET_T_CNT__": str(len(buckets["return_train"])),
        "__OUT_FLIGHTS__": _cards(buckets["outbound_flight"], "outbound", "Pick Flight"),
        "__OUT_TRAINS__": _cards(buckets["outbound_train"], "outbound", "Pick Train"),
        "__HOTELS__": _cards(hotels, "hotel", "Choose Stay"),
        "__CABS__": _cards(buckets["local_cab"], "local_cab", "Pick Cab"),
        "__RET_TRAINS__": _cards(buckets["return_train"], "return", "Pick Return Train"),
        "__RET_FLIGHTS__": _cards(buckets["return_flight"], "return", "Pick Return Flight"),
        "__DAYS__": days_html,
        "__WEATHER__": weather_html,
        "__TID_JSON__": json.dumps(trip_id),
        "__NIGHTS_JSON__": json.dumps(nights),
        "__ATTRACTIONS_JSON__": json.dumps(attractions),
        "__HOTELS_JSON__": hotels_json,
        "__SELECTED_JSON__": json.dumps(preselected),
        "__OUT_MODE_JSON__": json.dumps(out_mode),
        "__RET_MODE_JSON__": json.dumps(ret_mode),
    }
    for k, v in replacements.items():
        tpl = tpl.replace(k, v)
    return tpl


def _pdf_transport_table(title: str, subtitle: str, items: list[dict], selected_set: set[str]) -> str:
    if not items:
        return f'<h3>{html.escape(title)}</h3><p class="small-muted">No options listed.</p>'
    rows = ""
    for o in items:
        mark = '<span class="pill-ok">SELECTED</span>' if o.get("id") in selected_set else ""
        timing = html.escape(str(o.get("timing") or o.get("subtitle") or ""))
        dur = html.escape(str(o.get("duration") or ""))
        meta = html.escape(" • ".join(str(x) for x in (o.get("highlights") or [])))
        pol = html.escape(str(o.get("policy") or ""))
        rows += (
            f'<tr>'
            f'<td><strong>{html.escape(str(o.get("title","")))}</strong> {mark}<br/><span class="tiny">{timing}{(" • " + dur) if dur else ""}</span></td>'
            f'<td>{meta}</td>'
            f'<td>{pol}</td>'
            f'<td style="text-align:right;white-space:nowrap;"><strong>{html.escape(str(o.get("price_label","")))}</strong></td>'
            f'</tr>'
        )
    return (
        f'<h3>{html.escape(title)}</h3>'
        f'<div class="small-muted" style="margin-bottom:6px;">{html.escape(subtitle)}</div>'
        f'<table><thead><tr><th>Option & Timing</th><th>Highlights</th><th>Policy</th><th style="text-align:right;">Fare</th></tr></thead>'
        f'<tbody>{rows}</tbody></table>'
    )


def build_confirmed_trip_pdf(
    user_id: int,
    trip_id: str,
    proposal: dict,
    selected_ids: list[str],
) -> str:
    """
    Generates a rich, multi-page editorial travel PDF dossier containing:
      - Cover Page with Unsplash destination hero photo
      - Trip Overview, Mixed-Mode Combo Comparison & Locked Selections
      - Seasonal Risk & Backup Routes Advisory
      - Outbound Flights (3+) & Trains (3+) + Return Trains (3+) & Flights (3+)
      - Curated Hotels Dossier (3+ hotels): Real scraped photos, actual guest reviews,
        exact OpenStreetMap written address, clickable OSM link, live embedded OSM mini-map,
        and distance table to key sights
      - Local Cabs & Transfers Comparison (3+ options)
      - Full Detailed Day-by-Day Plan (ALL days, Morning/Afternoon/Evening/Dinner, INR costs)
      - Budget Ledger vs Target + Weather & Winter Packing Checklist
    """
    buckets = normalize_trip_options(proposal)
    all_opts = proposal.get("options", [])
    selected_set = set(selected_ids or [])
    nights = _trip_nights(proposal)

    chosen = [o for o in all_opts if o.get("id") in selected_set]
    if not chosen:
        for pool in (buckets["outbound_train"] or buckets["outbound_flight"], buckets["hotel"], buckets["local_cab"], buckets["return_train"] or buckets["return_flight"]):
            if pool:
                chosen.append(pool[0])
                selected_set.add(pool[0]["id"])

    cover_url = str(proposal.get("cover_photo_url") or "")
    cover_style = (
        f'background-image:linear-gradient(to bottom,rgba(15,23,19,0.22),rgba(15,23,19,0.86)),url("{html.escape(cover_url, quote=True)}");'
        if cover_url.startswith("http")
        else "background:linear-gradient(135deg,#1b4332,#0f172a);"
    )

    budget_raw = str(proposal.get("budget_inr") or proposal.get("budget") or "")
    budget_num = 0.0
    m_b = re.search(r"([0-9][0-9,]{2,})", budget_raw)
    if m_b:
        budget_num = float(m_b.group(1).replace(",", ""))

    # Combo comparison matrix (Flight Out + Train Back vs Train Both vs Flight Both)
    def _min_price(lst: list[dict]) -> float:
        vals = [_parse_num_price(x) for x in lst if _parse_num_price(x) > 0]
        return min(vals) if vals else 0.0

    min_of, min_ot = _min_price(buckets["outbound_flight"]), _min_price(buckets["outbound_train"])
    min_rf, min_rt = _min_price(buckets["return_flight"]), _min_price(buckets["return_train"])
    min_hotel_total = _min_price(buckets["hotel"]) * nights
    min_cab = _min_price(buckets["local_cab"])
    combo_rows = ""
    for label, out_p, ret_p in (
        ("Train Out + Train Back (Budget)", min_ot, min_rt),
        ("Flight Out + Train Back (Mixed — Fast Start)", min_of, min_rt),
        ("Train Out + Flight Back (Mixed — Easy Return)", min_ot, min_rf),
        ("Flight Out + Flight Back (Fastest)", min_of, min_rf),
    ):
        if out_p == 0 and ret_p == 0:
            continue
        est = out_p + ret_p + min_hotel_total + min_cab
        fit = (
            f'<span class="pill-ok">Within ₹{budget_num:,.0f}</span>' if (budget_num and est <= budget_num)
            else (f'<span class="pill-warn">+₹{est - budget_num:,.0f} over</span>' if budget_num else "")
        )
        combo_rows += (
            f'<tr><td><strong>{html.escape(label)}</strong></td>'
            f'<td>₹{out_p:,.0f}</td><td>₹{ret_p:,.0f}</td>'
            f'<td>₹{min_hotel_total:,.0f}</td><td>₹{min_cab:,.0f}</td>'
            f'<td><strong>₹{est:,.0f}</strong> {fit}</td></tr>'
        )

    # Locked selections summary
    locked_total = 0.0
    locked_rows = ""
    for o in chosen:
        p = _parse_num_price(o)
        cat_l = str(o.get("category") or "").replace("_", " ").title()
        line_p = p * nights if ("hotel" in cat_l.lower() and p > 0) else p
        locked_total += line_p
        locked_rows += (
            f'<tr><td><strong>{html.escape(cat_l)}</strong></td>'
            f'<td><strong>{html.escape(str(o.get("title","")))}</strong><br/><span class="tiny">{html.escape(str(o.get("subtitle","")))}</span></td>'
            f'<td style="text-align:right;">{html.escape(str(o.get("price_label","")))}'
            f'{(f"<br/><span class=\"tiny\">× {nights}N = ₹{line_p:,.0f}</span>" if "hotel" in cat_l.lower() and p > 0 else "")}</td>'
            f'<td><span class="pill-ok">Tab Ready (Hard-Stop at Pay)</span></td></tr>'
        )

    # Seasonal advisory
    sa = proposal.get("seasonal_analysis") or {}
    ex_rows = "".join(
        f'<tr><td><strong>{html.escape(str(e.get("place","")))}</strong></td><td>{html.escape(str(e.get("reason","")))}</td><td>{html.escape(str(e.get("recommended_instead","")))}</td></tr>'
        for e in sa.get("excluded_places", [])
    )
    alt_rows = "".join(
        f'<tr><td>{html.escape(str(a.get("primary_route","")))}</td><td>{html.escape(str(a.get("risk_trigger","")))}</td><td><strong>{html.escape(str(a.get("alternate_route","")))}</strong></td></tr>'
        for a in sa.get("alternate_routes", [])
    )

    # Hotel dossiers (3+ with real photos, gallery, actual reviews, OSM address & mini-map!)
    hotel_dossiers = ""
    map_init_items = []
    for idx, h in enumerate(buckets["hotel"]):
        h_title = str(h.get("title", f"Hotel {idx+1}"))
        is_sel = h.get("id") in selected_set
        gallery = h.get("gallery_urls") or ([h["photo_url"]] if h.get("photo_url") else [])
        main_img = gallery[0] if gallery else ""
        thumbs = gallery[1:3]
        psrc = str(h.get("photo_source") or "Web photo")
        photo_block = (
            f'<div class="hotel-img-wrap">'
            f'<img class="hotel-main-img" src="{html.escape(main_img, quote=True)}" alt="{html.escape(h_title, quote=True)}"/>'
            f'<div class="img-cap">Photo source: {html.escape(psrc)}</div>'
            + (
                '<div class="thumb-row">' + "".join(
                    f'<img class="hotel-thumb" src="{html.escape(u, quote=True)}" alt="Property view"/>' for u in thumbs
                ) + '</div>' if thumbs else ""
            )
            + '</div>'
            if main_img.startswith("http")
            else '<div class="hotel-img-placeholder">No verified photo retrieved — check booking link</div>'
        )

        # Actual reviews block (never fabricated!)
        real_revs = h.get("real_reviews") or []
        rat = h.get("rating")
        rcnt = h.get("review_count")
        rsrc = h.get("rating_source") or ""
        rating_head = (
            f'<span class="rating-badge">★ {html.escape(str(rat))}{f" ({rcnt:,} ratings)" if rcnt else ""}{f" • {html.escape(rsrc)}" if rsrc else ""}</span>'
            if rat else '<span class="rating-badge-muted">Live rating unavailable during scrape</span>'
        )
        if real_revs:
            rev_html = "".join(
                f'<div class="rev-item">“{html.escape(str(rv.get("text","")))}”'
                f'<div class="tiny">— {html.escape(str(rv.get("author","Guest")))}'
                f'{(" • " + html.escape(str(rv.get("source","")))) if rv.get("source") else ""}'
                f'{(" • " + html.escape(str(rv.get("date","")))) if rv.get("date") else ""}</div></div>'
                for rv in real_revs[:3]
            )
        else:
            rev_html = '<div class="tiny">No live guest review text returned during automated fetch; inspect the booking page before paying.</div>'

        # OpenStreetMap address & live embedded map
        addr = str(h.get("address") or "Verify exact address on OpenStreetMap link").strip()
        osm_url = str(h.get("osm_url") or "")
        lat, lng = h.get("lat"), h.get("lng")
        map_div = ""
        if lat and lng:
            mid = f"osm-map-{idx}"
            map_init_items.append({"id": mid, "lat": float(lat), "lng": float(lng), "title": h_title})
            map_div = (
                f'<div id="{mid}" class="pdf-osm-map"></div>'
                f'<div class="tiny" style="margin-top:4px;">'
                f'Coords: {float(lat):.5f}, {float(lng):.5f} • '
                f'<a href="{html.escape(osm_url, quote=True)}" style="color:#0369a1;">Open on OpenStreetMap ↗</a> • '
                f'© OpenStreetMap contributors</div>'
            )

        dists_html = ""
        if h.get("nearby_distances"):
            chips = "".join(
                f'<span class="dist-chip">{html.escape(str(d["name"]))}: <strong>{d["km"]} km</strong> (~{d["mins"]}m)</span>'
                for d in h["nearby_distances"][:6]
            )
            dists_html = f'<div style="margin-top:8px;"><div class="tiny"><strong>Distances from Property:</strong></div><div class="chip-wrap">{chips}</div></div>'

        p_night = _parse_num_price(h)
        stay_tot = f"₹{p_night * nights:,.0f} est. for {nights} nights" if p_night else ""
        hotel_dossiers += (
            f'<div class="hotel-dossier">'
            f'<div class="dossier-head">'
            f'<div><span class="opt-num">STAY {idx+1}</span> {"<span class=\"pill-ok\">SELECTED</span>" if is_sel else ""}'
            f'<h3>{html.escape(h_title)}</h3>'
            f'<div class="tiny">{html.escape(str(h.get("subtitle","")))}</div></div>'
            f'<div style="text-align:right;"><div class="price-big">{html.escape(str(h.get("price_label","")))}</div>'
            f'<div class="tiny">{html.escape(stay_tot)}</div></div></div>'
            f'<div class="dossier-grid">'
            f'<div>{photo_block}<div class="addr-box"><strong>Written Address (OpenStreetMap):</strong><br/>{html.escape(addr)}</div></div>'
            f'<div>{map_div}{dists_html}</div></div>'
            f'<div class="rev-box">{rating_head}{rev_html}</div>'
            f'<div class="tiny" style="margin-top:6px;"><strong>Highlights:</strong> {html.escape(" • ".join(str(x) for x in h.get("highlights", [])))} | '
            f'<strong>Cancellation:</strong> {html.escape(str(h.get("policy","Check property page")))}</div>'
            f'</div>'
        )

    # Cabs table (3+ options)
    cab_rows = ""
    for c in buckets["local_cab"]:
        mark = '<span class="pill-ok">SELECTED</span>' if c.get("id") in selected_set else ""
        cab_rows += (
            f'<tr><td><strong>{html.escape(str(c.get("title","")))}</strong> {mark}<br/><span class="tiny">{html.escape(str(c.get("subtitle","")))}</span></td>'
            f'<td>{html.escape(" • ".join(str(x) for x in c.get("highlights", [])))}</td>'
            f'<td>{html.escape(str(c.get("policy","")))}</td>'
            f'<td style="text-align:right;"><strong>{html.escape(str(c.get("price_label","")))}</strong></td></tr>'
        )

    # Detailed Day-by-Day Plan (ALL days!)
    days_blocks = ""
    for d in proposal.get("daily_itinerary", []):
        rows_a = ""
        for a in d.get("activities", []):
            cost = html.escape(str(a.get("cost_inr", "—")))
            tip = html.escape(str(a.get("tip", "")))
            spot = f' <span class="tiny">({html.escape(str(a.get("location","")))})</span>' if a.get("location") else ""
            rows_a += (
                f'<tr><td style="width:115px;font-weight:700;color:#1b4332;">{html.escape(str(a.get("time","")))}</td>'
                f'<td>{html.escape(str(a.get("activity","")))}{spot}'
                f'{(f"<div class=\"tiny\" style=\"color:#57534e;margin-top:2px;\">Practical note: {tip}</div>" if tip else "")}</td>'
                f'<td style="width:90px;text-align:right;white-space:nowrap;">{cost}</td></tr>'
            )
        day_meta = " • ".join(
            str(x) for x in (d.get("date", ""), d.get("stay_base", ""), f"Est. day spend: {d.get('daily_budget_inr','')}" if d.get("daily_budget_inr") else "") if x
        )
        days_blocks += (
            f'<div class="day-section">'
            f'<div class="day-banner"><div><span class="day-kicker">DAY {html.escape(str(d.get("day_num","")))}</span> '
            f'<strong>{html.escape(str(d.get("theme","")))}</strong></div>'
            f'<div class="tiny" style="color:#e7e5e4;">{html.escape(day_meta)}</div></div>'
            f'<table class="day-table"><tbody>{rows_a}</tbody></table>'
            f'</div>'
        )

    weather_rows = "".join(
        f'<tr><td><strong>{html.escape(str(w.get("place","")))}</strong></td><td>{html.escape(str(w.get("temp","")))}</td><td>{html.escape(str(w.get("advice","")))}</td></tr>'
        for w in proposal.get("weather_summary", [])
    )
    packing_items = proposal.get("packing_checklist") or [
        "Thermal base layers (top & bottom) + fleece mid-layer + windproof down jacket",
        "Waterproof trekking/snow boots with grip soles + woollen socks (3–4 pairs)",
        "Warm beanie, touchscreen gloves, muffler/neck gaiter & UV sunglasses (snow glare)",
        "Moisturiser, lip balm, SPF 50 sunscreen & personal medicines",
        "20,000 mAh power bank (cold drains phone batteries rapidly) & offline maps downloaded",
        "Government photo ID for hotel/rail check-in (carried physically; never shared with bots)",
    ]
    packing_html = "".join(f"<li>{html.escape(str(p))}</li>" for p in packing_items)

    tpl = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="referrer" content="strict-origin-when-cross-origin"/>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"/>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>
<style>
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif; color:#1c1917; background:#faf8f2; font-size:11px; line-height:1.45; }
  .page-break { page-break-before:always; }
  .cover { height:258mm; __COVER_STYLE__; background-size:cover; background-position:center; color:#fff; padding:26mm 18mm 20mm; display:flex; flex-direction:column; justify-content:space-between; border-radius:4px; }
  .cover-tag { display:inline-block; background:#b45309; color:#fff; padding:4px 12px; border-radius:999px; font-size:10px; font-weight:700; letter-spacing:.12em; text-transform:uppercase; }
  .cover h1 { font-family:Georgia,serif; font-size:42px; font-weight:400; line-height:1.12; margin:14px 0 10px; }
  .cover-sub { font-size:15px; color:#e7e5e4; max-width:520px; line-height:1.55; }
  .cover-meta { display:grid; grid-template-columns:repeat(4,1fr); gap:10px; border-top:1px solid rgba(255,255,255,.35); padding-top:14px; }
  .cover-meta div span { display:block; font-size:9px; text-transform:uppercase; letter-spacing:.1em; color:#d6d3d1; }
  .cover-meta div strong { font-size:13px; color:#fff; }
  h2 { font-family:Georgia,serif; font-size:22px; font-weight:400; color:#1b4332; border-bottom:2px solid #1b4332; padding-bottom:4px; margin:16px 0 10px; }
  h3 { font-family:Georgia,serif; font-size:15px; font-weight:600; color:#1c1917; margin:14px 0 4px; }
  table { width:100%; border-collapse:collapse; background:#fff; margin:6px 0 14px; font-size:10.5px; }
  th { background:#1b4332; color:#fff; text-align:left; padding:7px 8px; font-weight:600; }
  td { padding:7px 8px; border-bottom:1px solid #e7e5e4; vertical-align:top; }
  .tiny { font-size:9.3px; color:#57534e; line-height:1.35; }
  .small-muted { font-size:10px; color:#57534e; }
  .pill-ok { background:#dcfce7; color:#166534; font-size:8.5px; font-weight:700; padding:2px 6px; border-radius:999px; display:inline-block; }
  .pill-warn { background:#fee2e2; color:#991b1b; font-size:8.5px; font-weight:700; padding:2px 6px; border-radius:999px; display:inline-block; }
  .summary-box { background:#fff; border-left:4px solid #b45309; padding:10px 14px; margin-bottom:14px; font-size:11.5px; line-height:1.55; }
  .hotel-dossier { background:#fff; border:1px solid #d6d3d1; border-radius:8px; padding:12px; margin-bottom:14px; break-inside:avoid; }
  .dossier-head { display:flex; justify-content:space-between; border-bottom:1px solid #e7e5e4; padding-bottom:6px; margin-bottom:8px; }
  .dossier-head h3 { margin:2px 0; font-size:16px; }
  .opt-num { background:#1b4332; color:#fff; font-size:8.5px; font-weight:700; padding:2px 6px; border-radius:4px; letter-spacing:.08em; }
  .price-big { font-size:16px; font-weight:700; color:#1b4332; }
  .dossier-grid { display:grid; grid-template-columns:1.1fr 0.9fr; gap:12px; }
  .hotel-main-img { width:100%; height:155px; object-fit:cover; border-radius:6px; display:block; background:#e7e5e4; }
  .img-cap { font-size:8.5px; color:#57534e; margin-top:2px; }
  .thumb-row { display:grid; grid-template-columns:1fr 1fr; gap:5px; margin-top:5px; }
  .hotel-thumb { width:100%; height:58px; object-fit:cover; border-radius:4px; }
  .hotel-img-placeholder { background:#f5f2eb; height:150px; display:flex; align-items:center; justify-content:center; border-radius:6px; color:#78716c; }
  .addr-box { margin-top:7px; background:#f5f2eb; padding:6px 8px; border-radius:5px; font-size:9.8px; }
  .pdf-osm-map { width:100%; height:178px; border:1px solid #cbd5e1; border-radius:6px; background:#e5e7eb; }
  .chip-wrap { display:flex; flex-wrap:wrap; gap:4px; margin-top:4px; }
  .dist-chip { background:#f5f2eb; border:1px solid #e2ddd2; padding:2px 6px; border-radius:4px; font-size:8.8px; }
  .rev-box { margin-top:8px; background:#faf8f2; border:1px solid #e7e5e4; border-radius:6px; padding:7px 9px; }
  .rating-badge { display:inline-block; background:#1b4332; color:#fff; font-size:9.5px; font-weight:700; padding:2px 8px; border-radius:999px; margin-bottom:5px; }
  .rating-badge-muted { display:inline-block; background:#e7e5e4; color:#57534e; font-size:9px; padding:2px 8px; border-radius:999px; margin-bottom:4px; }
  .rev-item { font-size:9.5px; font-style:italic; margin-top:4px; padding-left:7px; border-left:2px solid #b45309; color:#292524; }
  .day-section { background:#fff; border:1px solid #d6d3d1; border-radius:7px; overflow:hidden; margin-bottom:12px; break-inside:avoid; }
  .day-banner { background:#1b4332; color:#fff; padding:7px 12px; display:flex; justify-content:space-between; align-items:center; }
  .day-kicker { background:#b45309; font-size:8.5px; font-weight:700; padding:2px 6px; border-radius:4px; margin-right:6px; }
  .day-table { margin:0; }
  .day-table td { padding:6px 10px; font-size:10px; }
  ul.pack { columns:2; font-size:10px; padding-left:16px; line-height:1.6; }
  .total-strip { background:#1b4332; color:#fff; padding:10px 14px; border-radius:6px; display:flex; justify-content:space-between; font-size:12.5px; font-weight:700; margin-top:6px; }
</style>
</head>
<body>

<div class="cover">
  <div>
    <span class="cover-tag">Personalized Travel Dossier</span>
    <h1>__TRIP_TITLE__</h1>
    <div class="cover-sub">__OVERVIEW__</div>
  </div>
  <div class="cover-meta">
    <div><span>Route</span><strong>__ORIGIN__ ↔ __DEST__</strong></div>
    <div><span>Travel Dates</span><strong>__DATES__</strong></div>
    <div><span>Travellers</span><strong>__COMPANIONS__</strong></div>
    <div><span>Target Budget</span><strong>__BUDGET__</strong></div>
  </div>
</div>

<div class="page-break">
  <h2>Trip Summary & Combo Cost Matrix</h2>
  <div class="summary-box">__OVERVIEW__</div>
  <h3>Your Locked Booking Selections (All 4 Segments Hard-Stopped at Pay)</h3>
  <table>
    <thead><tr><th>Segment</th><th>Selected Option</th><th style="text-align:right;">Cost</th><th>Automation Status</th></tr></thead>
    <tbody>__LOCKED_ROWS__</tbody>
  </table>
  <div class="total-strip"><span>Estimated Combined Locked Total</span><span>₹__LOCKED_TOTAL__</span></div>

  __COMBO_SECTION__
  __SEASONAL_SECTION__
</div>

<div class="page-break">
  <h2>Transport Options — Outbound & Return (Flight vs Train)</h2>
  <p class="small-muted">You can freely mix modes — for example, take a Flight outbound to save travel time and return by Train to stay within budget.</p>
  __TBL_OUT_FLIGHTS__
  __TBL_OUT_TRAINS__
  __TBL_RET_TRAINS__
  __TBL_RET_FLIGHTS__
</div>

<div class="page-break">
  <h2>Curated Hotels — Real Photos, Reviews & OpenStreetMap Locations</h2>
  <p class="small-muted">Every property below displays real web/listing photos (never generic stock substituted silently), verified OpenStreetMap street addresses, embedded OpenStreetMap pins, and scraped guest reviews where available.</p>
  __HOTEL_DOSSIERS__
</div>

<div class="page-break">
  <h2>Local Cabs & Sightseeing Transfer Options</h2>
  <table>
    <thead><tr><th>Option & Vehicle</th><th>Inclusions / Notes</th><th>Cancellation</th><th style="text-align:right;">Rate</th></tr></thead>
    <tbody>__CAB_ROWS__</tbody>
  </table>
  <h2>Complete Day-by-Day Plan</h2>
  __DAYS_BLOCKS__
</div>

<div class="page-break">
  <h2>Weather Outlook, Packing & Final Checks</h2>
  <table>
    <thead><tr><th>Location</th><th>Expected Temp</th><th>Weather Guidance</th></tr></thead>
    <tbody>__WEATHER_ROWS__</tbody>
  </table>
  <h3>Recommended Packing Checklist</h3>
  <ul class="pack">__PACKING_HTML__</ul>
  <div class="summary-box" style="margin-top:16px;">
    <strong>Payment & Safety Reminder:</strong> All MakeMyTrip checkout tabs are prepared automatically and <strong>hard-stopped strictly at the Pay button</strong>. Review exact cancellation rules, baggage limits, train berth/quota, and hotel taxes before authorizing payment manually.
  </div>
</div>

<script>
const MAP_ITEMS = __MAP_ITEMS_JSON__;
MAP_ITEMS.forEach(item => {
  try {
    const el = document.getElementById(item.id);
    if (!el) return;
    const m = L.map(item.id, { zoomControl: false, attributionControl: false, fadeAnimation: false, zoomAnimation: false })
      .setView([item.lat, item.lng], 15);
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
      referrerPolicy: 'strict-origin-when-cross-origin',
      maxZoom: 19
    }).addTo(m);
    L.marker([item.lat, item.lng]).addTo(m);
  } catch (_) {}
});
</script>
</body>
</html>"""

    combo_section = (
        f'<h3>Mixed-Mode Budget Comparison ({nights} Nights Stay + Local Cab)</h3>'
        f'<table><thead><tr><th>Transport Combination</th><th>Out</th><th>Return</th><th>Stay ({nights}N)</th><th>Cab</th><th>Est. Total</th></tr></thead>'
        f'<tbody>{combo_rows}</tbody></table>'
        if combo_rows else ""
    )
    seasonal_section = ""
    if sa:
        seasonal_section = (
            f'<h3>Seasonal Risk Advisory — {html.escape(str(sa.get("travel_month_season","")))}</h3>'
            f'<p class="small-muted">{html.escape(str(sa.get("weather_assessment","")))}</p>'
            + (f'<table><thead><tr><th>Skip / Avoid</th><th>Why</th><th>Visit Instead</th></tr></thead><tbody>{ex_rows}</tbody></table>' if ex_rows else "")
            + (f'<table><thead><tr><th>Primary Route</th><th>Risk Trigger</th><th>Backup Route</th></tr></thead><tbody>{alt_rows}</tbody></table>' if alt_rows else "")
        )

    repl = {
        "__COVER_STYLE__": cover_style,
        "__TRIP_TITLE__": html.escape(str(proposal.get("trip_title", "Personalized Trip Itinerary"))),
        "__OVERVIEW__": html.escape(str(proposal.get("overview_paragraph", ""))),
        "__ORIGIN__": html.escape(str(proposal.get("origin", ""))),
        "__DEST__": html.escape(str(proposal.get("destination", ""))),
        "__DATES__": html.escape(str(proposal.get("travel_dates", ""))),
        "__COMPANIONS__": html.escape(str(proposal.get("companions", "Solo"))),
        "__BUDGET__": html.escape(budget_raw or f"₹{locked_total:,.0f}"),
        "__LOCKED_ROWS__": locked_rows,
        "__LOCKED_TOTAL__": f"{locked_total:,.0f}",
        "__COMBO_SECTION__": combo_section,
        "__SEASONAL_SECTION__": seasonal_section,
        "__TBL_OUT_FLIGHTS__": _pdf_transport_table("Outbound Flights (3+ Options)", "Fastest way to reach the destination hub.", buckets["outbound_flight"], selected_set),
        "__TBL_OUT_TRAINS__": _pdf_transport_table("Outbound Trains (3+ Options)", "Best value for tight budgets & overnight journeys.", buckets["outbound_train"], selected_set),
        "__TBL_RET_TRAINS__": _pdf_transport_table("Return Trains (3+ Options)", "Ideal return paired with either Flight or Train outbound.", buckets["return_train"], selected_set),
        "__TBL_RET_FLIGHTS__": _pdf_transport_table("Return Flights (3+ Options)", "Quick return back home.", buckets["return_flight"], selected_set),
        "__HOTEL_DOSSIERS__": hotel_dossiers or '<p class="small-muted">No hotels supplied.</p>',
        "__CAB_ROWS__": cab_rows or '<tr><td colspan="4">No cab options supplied.</td></tr>',
        "__DAYS_BLOCKS__": days_blocks or '<p class="small-muted">No daily schedule supplied.</p>',
        "__WEATHER_ROWS__": weather_rows,
        "__PACKING_HTML__": packing_html,
        "__MAP_ITEMS_JSON__": json.dumps(map_init_items),
    }
    for k, v in repl.items():
        tpl = tpl.replace(k, v)

    out_path = f"trip_confirmed_{user_id}_{trip_id}.pdf"
    return _run_sync(_html_to_pdf_async(tpl, out_path, wait_for_maps=bool(map_init_items)))