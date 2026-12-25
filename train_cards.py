import html
import asyncio
from playwright.async_api import async_playwright


def _avail_color(avail_txt: str) -> str:
    u = (avail_txt or "").upper()
    if "AVAILABLE" in u or "AVL" in u:
        return "#15803D"
    if "RAC" in u:
        return "#B45309"
    if "WL" in u or "REGRET" in u or "NOT AVAILABLE" in u:
        return "#B91C1C"
    return "#64748B"


async def _render_cards_async(user_id: int, train_data: dict) -> list[str]:
    trains = train_data.get("trains", [])[:4]
    verified_date = train_data.get("verified_date_label") or train_data.get("travel_date", "")
    if not trains:
        return []

    paths = []
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, channel="chrome")
        try:
            page = await browser.new_page(viewport={"width": 860, "height": 540}, device_scale_factor=2)

            for idx, tr in enumerate(trains):
                start_fare = tr.get("starting_fare_inr", 0)
                fare_badge = f"From ₹{start_fare:,}" if start_fare else "Check Live Fare"
                class_boxes = ""
                for cf in tr.get("class_fares", [])[:4]:
                    f_txt = f"₹{cf['fare_inr']:,}" if cf.get("fare_inr") else "Check MMT"
                    av_txt = str(cf.get("availability_hint", ""))
                    av_clr = _avail_color(av_txt)
                    class_boxes += f"""
                    <div class="cls-box">
                        <div class="cls-code">{html.escape(str(cf.get('class_code', '')))}</div>
                        <div class="cls-fare">{html.escape(f_txt)}</div>
                        <div class="cls-avail" style="color:{av_clr};font-weight:700;">{html.escape(av_txt)}</div>
                    </div>
                    """

                berth_badge = (
                    '<span class="berth-badge">LOWER BERTH REQ.</span>'
                    if tr.get("berth_preference") == "Lower"
                    else ""
                )

                doc = f"""
                <!DOCTYPE html>
                <html>
                <head>
                <meta charset="utf-8"/>
                <style>
                    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
                    body {{
                        width: 860px; height: 540px;
                        background: #FAF6F0;
                        font-family: -apple-system, BlinkMacSystemFont, 'SF Pro Display', 'Segoe UI', Roboto, sans-serif;
                        color: #1F1E1C;
                        padding: 28px 34px;
                        display: flex; flex-direction: column; justify-content: space-between;
                    }}
                    .top-row {{ display: flex; justify-content: space-between; align-items: center; border-bottom: 1px solid #E5DDD0; padding-bottom: 16px; }}
                    .title-wrap {{ display: flex; align-items: center; gap: 12px; }}
                    .num-pill {{ background: #2D2B28; color: #FFF; font-weight: 700; font-size: 16px; padding: 6px 13px; border-radius: 8px; }}
                    .train-title {{ font-size: 23px; font-weight: 700; letter-spacing: -0.3px; }}
                    .price-pill {{ background: #E6F4EE; color: #166534; font-weight: 700; font-size: 20px; padding: 6px 14px; border-radius: 10px; }}
                    .mid-row {{ display: flex; justify-content: space-between; align-items: center; margin: 18px 0; }}
                    .stn-block {{ width: 30%; }}
                    .stn-block.right {{ text-align: right; }}
                    .date-lbl {{ font-size: 13px; color: #78716C; margin-bottom: 4px; }}
                    .time-big {{ font-size: 34px; font-weight: 800; letter-spacing: -0.5px; color: #111; }}
                    .stn-code {{ font-size: 15px; font-weight: 600; color: #57534E; margin-top: 2px; }}
                    .dur-block {{ width: 36%; text-align: center; }}
                    .dur-line {{ border-top: 2px dashed #CBD5E1; margin: 10px 0; }}
                    .dur-txt {{ font-size: 15px; font-weight: 600; color: #475569; }}
                    .meta-row {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px; gap: 8px; }}
                    .tag-wrap {{ display: flex; gap: 8px; align-items: center; }}
                    .tag-badge {{ background: #DCFCE7; color: #166534; font-size: 11.5px; font-weight: 700; padding: 5px 11px; border-radius: 6px; letter-spacing: 0.4px; }}
                    .berth-badge {{ background: #FEF3C7; color: #92400E; font-size: 11.5px; font-weight: 700; padding: 5px 11px; border-radius: 6px; }}
                    .days-txt {{ font-size: 13.5px; color: #57534E; font-weight: 500; }}
                    .cls-grid {{ display: flex; gap: 12px; margin-bottom: 16px; }}
                    .cls-box {{
                        flex: 1; background: #FFFFFF; border: 1px solid #E2DDD5;
                        border-radius: 12px; padding: 14px 16px;
                    }}
                    .cls-code {{ font-size: 15px; font-weight: 700; color: #334155; }}
                    .cls-fare {{ font-size: 21px; font-weight: 800; color: #15803D; margin: 5px 0; }}
                    .cls-avail {{ font-size: 12.5px; }}
                    .note-txt {{ font-size: 14px; color: #57534E; margin-bottom: 12px; }}
                    .foot-row {{ display: flex; justify-content: space-between; align-items: center; border-top: 1px solid #E5DDD0; padding-top: 12px; font-size: 13px; color: #78716C; }}
                    .brand {{ font-size: 17px; font-weight: 800; color: #1F1E1C; }}
                </style>
                </head>
                <body>
                    <div>
                        <div class="top-row">
                            <div class="title-wrap">
                                <span class="num-pill">{idx + 1}</span>
                                <span class="train-title">#{html.escape(str(tr.get('train_number', '')))} {html.escape(str(tr.get('train_name', '')))}</span>
                            </div>
                            <div class="price-pill">{html.escape(fare_badge)}</div>
                        </div>

                        <div class="mid-row">
                            <div class="stn-block">
                                <div class="date-lbl">{html.escape(str(verified_date))}</div>
                                <div class="time-big">{html.escape(str(tr.get('departure_time', '')))}</div>
                                <div class="stn-code">{html.escape(str(tr.get('from_station', '')))}</div>
                            </div>
                            <div class="dur-block">
                                <div class="dur-line"></div>
                                <div class="dur-txt">{html.escape(str(tr.get('duration', '')))}</div>
                            </div>
                            <div class="stn-block right">
                                <div class="date-lbl">Arrival</div>
                                <div class="time-big">{html.escape(str(tr.get('arrival_time', '')))}</div>
                                <div class="stn-code">{html.escape(str(tr.get('to_station', '')))}</div>
                            </div>
                        </div>

                        <div class="meta-row">
                            <div class="tag-wrap">
                                <span class="tag-badge">LIVE MAKEMYTRIP ✓</span>
                                {berth_badge}
                            </div>
                            <span class="days-txt">Runs: {html.escape(str(tr.get('running_days', '')))}</span>
                        </div>

                        <div class="cls-grid">{class_boxes}</div>
                        <div class="note-txt">{html.escape(str(tr.get('highlight_note', '')))}</div>
                    </div>

                    <div class="foot-row">
                        <span>Option #{idx + 1} • Tap button below in chat to lock & open MakeMyTrip Railways</span>
                        <span class="brand">Instinct</span>
                    </div>
                </body>
                </html>
                """
                out_path = f"train_card_{user_id}_{idx + 1}.png"
                await page.set_content(doc, wait_until="load")
                await page.screenshot(path=out_path)
                paths.append(out_path)
        finally:
            await browser.close()
    return paths


def generate_train_flashcard_images(user_id: int, train_data: dict) -> list[str]:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            return pool.submit(asyncio.run, _render_cards_async(user_id, train_data)).result()
    return asyncio.run(_render_cards_async(user_id, train_data))