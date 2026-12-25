import os
import io
import html
import json
import time
import hmac
import base64
import hashlib
import smtplib
from email.message import EmailMessage
from urllib.parse import quote, parse_qs, urlparse
import httpx
import qrcode
from fastapi import FastAPI, Form, HTTPException, Request, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response
from playwright.async_api import async_playwright
from dotenv import load_dotenv
import vault_db
import google_workspace
from trip_pdf_builder import build_confirmed_trip_pdf, enrich_hotel_photos, render_interactive_trip_html

load_dotenv()
app = FastAPI(title="Instinct AI Vault & Trip Server")
BOT_TOKEN = (os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or "").strip().strip('"').strip("'")

ACTIVE_BROWSERS: dict = {}
_CDP_PLAYWRIGHT = None
_CDP_BROWSERS: dict[int, object] = {}

_ALLOWED_UPI_SCHEMES = ("upi://pay?", "tez://upi/pay?", "phonepe://pay?", "paytmmp://pay?", "bhim://upi/pay?")


def register_user_browser(user_id: int, browser_session):
    ACTIVE_BROWSERS[int(user_id)] = browser_session


def _hmac_secret() -> bytes:
    return os.getenv("HMAC_SIGNING_SECRET", "change_this_secret").encode()


def _b64url_encode(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii").rstrip("=")


def _b64url_decode(tok: str) -> str:
    pad = "=" * ((4 - len(tok) % 4) % 4)
    return base64.urlsafe_b64decode((tok + pad).encode("ascii")).decode("utf-8")


def _normalize_upi_to_standard(uri: str) -> str:
    """Normalizes GPay/PhonePe/Paytm/BHIM UPI URIs to upi://pay?<query> without altering params/signatures."""
    s = (uri or "").strip()
    if "?" not in s:
        return ""
    low = s.lower()
    if not any(low.startswith(p) for p in _ALLOWED_UPI_SCHEMES):
        return ""
    query = s.split("?", 1)[1].strip()
    if not query:
        return ""
    return f"upi://pay?{query}"


def _qr_data_url(payload: str) -> str:
    try:
        qr = qrcode.QRCode(box_size=6, border=2)
        qr.add_data(payload)
        qr.make(fit=True)
        img = qr.make_image(fill_color="#111827", back_color="#FFFFFF")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


def create_live_session_link(user_id: int, tab_idx: int = 0) -> str:
    expires = int(time.time()) + 3600
    sig = hmac.new(_hmac_secret(), f"live:{user_id}:{tab_idx}:{expires}".encode(), hashlib.sha256).hexdigest()
    base = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return f"{base}/live_session?uid={user_id}&tab={tab_idx}&exp={expires}&sig={sig}"


def _verify_live_sig(uid: int, tab: int, exp: int, sig: str) -> bool:
    try:
        if int(time.time()) > int(exp):
            return False
        expected = hmac.new(_hmac_secret(), f"live:{uid}:{tab}:{exp}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sig or "")
    except Exception:
        return False


async def _get_target_page(uid: int, tab: int):
    global _CDP_PLAYWRIGHT
    uid = int(uid)
    session = ACTIVE_BROWSERS.get(uid)
    if session and getattr(session, "context", None):
        pages = [p for p in session.context.pages if not p.is_closed()]
        if pages:
            idx = max(0, min(tab, len(pages) - 1))
            return pages, pages[idx]

    cdp_url = vault_db.get_browser_cdp(uid)
    if not cdp_url:
        return [], None

    try:
        if _CDP_PLAYWRIGHT is None:
            _CDP_PLAYWRIGHT = await async_playwright().start()
        browser = _CDP_BROWSERS.get(uid)
        if not browser or not browser.is_connected():
            browser = await _CDP_PLAYWRIGHT.chromium.connect_over_cdp(cdp_url)
            _CDP_BROWSERS[uid] = browser
        all_pages = []
        for ctx in browser.contexts:
            all_pages.extend([p for p in ctx.pages if not p.is_closed()])
        if not all_pages:
            return [], None
        idx = max(0, min(tab, len(all_pages) - 1))
        return all_pages, all_pages[idx]
    except Exception:
        return [], None


@app.get("/live_session", response_class=HTMLResponse)
async def live_remote_browser_view(uid: int, tab: int = 0, exp: int = 0, sig: str = ""):
    if not _verify_live_sig(uid, tab, exp, sig):
        raise HTTPException(status_code=403, detail="Live session link expired or invalid.")

    pages, page = await _get_target_page(uid, tab)
    if not page:
        return HTMLResponse("<h3>No active Chrome session found on server. Trigger Auto-Fill in Telegram first.</h3>", status_code=404)

    total_tabs = max(1, len(pages))
    safe_sig_q = quote(sig, safe="")
    tab_pills = "".join(
        f'<a class="tab-pill {"active" if i == tab else ""}" href="/live_session?uid={uid}&tab={i}&exp={exp}&sig={safe_sig_q}">Tab {i + 1}</a>'
        for i in range(total_tabs)
    )

    return HTMLResponse(f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
      <meta charset="utf-8"/>
      <meta name="viewport" content="width=device-width, initial-scale=1"/>
      <title>Instinct AI — Live Checkout</title>
      <style>
        body {{ margin: 0; background: #111827; color: #F9FAFB; font-family: -apple-system, sans-serif; }}
        .bar {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; padding: 10px 14px; background: #1F2937; border-bottom: 1px solid #374151; }}
        .tabs {{ display: flex; gap: 6px; flex-wrap: wrap; }}
        .tab-pill {{ padding: 6px 12px; border-radius: 16px; text-decoration: none; font-size: 12px; font-weight: 700; color: #D1D5DB; background: #374151; }}
        .tab-pill.active {{ background: #22C55E; color: #052E16; }}
        .controls {{ display: flex; gap: 6px; align-items: center; flex-wrap: wrap; }}
        input {{ padding: 6px 10px; border-radius: 8px; border: 1px solid #4B5563; background: #111827; color: #FFF; font-size: 13px; min-width: 190px; }}
        button {{ padding: 6px 12px; border-radius: 8px; border: none; background: #2563EB; color: #FFF; font-weight: 700; font-size: 12px; cursor: pointer; }}
        .hint {{ font-size: 12px; color: #9CA3AF; padding: 6px 14px; background: #0F172A; display: flex; justify-content: space-between; align-items: center; }}
        .status {{ font-size: 12px; color: #22C55E; font-weight: 600; }}
        .viewport-wrap {{ position: relative; display: flex; justify-content: center; padding: 10px; overflow: auto; }}
        .stage {{ position: relative; display: inline-block; max-width: 100%; }}
        #screen {{ display: block; max-width: 100%; height: auto; border: 2px solid #374151; border-radius: 10px; cursor: crosshair; touch-action: manipulation; box-shadow: 0 10px 30px rgba(0,0,0,0.5); }}
        #ripple {{ position: absolute; width: 18px; height: 18px; border-radius: 50%; background: rgba(34,197,94,0.85); border: 2px solid #fff; pointer-events: none; transform: translate(-50%, -50%); display: none; }}
      </style>
    </head>
    <body>
      <div class="bar">
        <div class="tabs">{tab_pills}</div>
        <div class="controls">
          <input id="typeInput" type="text" placeholder="Type text / city / OTP..." onkeydown="if(event.key==='Enter') sendType(true)"/>
          <button onclick="sendType(false)">Send Text</button>
          <button style="background:#16A34A;" onclick="sendKey('Enter')">Enter ↵</button>
          <button style="background:#4B5563;" onclick="sendScroll(450)">Scroll ↓</button>
          <button style="background:#4B5563;" onclick="sendScroll(-450)">Scroll ↑</button>
          <button style="background:#6B7280;" onclick="refreshNow()">Refresh</button>
        </div>
      </div>
      <div class="hint">
        <span>Tap directly on the page to click fields, dates, or Pay. Every click forwards to your live Chrome tab.</span>
        <span id="status" class="status">Connected</span>
      </div>
      <div class="viewport-wrap">
        <div class="stage">
          <img id="screen" src="/live_session/frame?uid={uid}&tab={tab}&exp={exp}&sig={safe_sig_q}&t=0" alt="Live Chrome Checkout"/>
          <div id="ripple"></div>
        </div>
      </div>

      <script>
        const UID = {uid};
        const TAB = {tab};
        const EXP = {exp};
        const SIG = {json.dumps(sig)};
        const img = document.getElementById("screen");
        const ripple = document.getElementById("ripple");
        const statusEl = document.getElementById("status");
        let loadingFrame = false;

        function setStatus(msg, isErr) {{
          statusEl.textContent = msg;
          statusEl.style.color = isErr ? "#F87171" : "#22C55E";
        }}

        function refreshNow() {{
          if (loadingFrame) return;
          loadingFrame = true;
          const nextUrl = `/live_session/frame?uid=${{UID}}&tab=${{TAB}}&exp=${{EXP}}&sig=${{encodeURIComponent(SIG)}}&t=${{Date.now()}}`;
          const loader = new Image();
          loader.onload = () => {{
            img.src = nextUrl;
            loadingFrame = false;
            setStatus("Live", false);
          }};
          loader.onerror = () => {{
            loadingFrame = false;
            setStatus("Reconnecting...", true);
          }};
          loader.src = nextUrl;
        }}

        async function pollLoop() {{
          while (true) {{
            refreshNow();
            await new Promise(r => setTimeout(r, 900));
          }}
        }}
        pollLoop();

        function showRipple(clientX, clientY) {{
          const rect = img.getBoundingClientRect();
          ripple.style.left = `${{clientX - rect.left}}px`;
          ripple.style.top = `${{clientY - rect.top}}px`;
          ripple.style.display = "block";
          setTimeout(() => {{ ripple.style.display = "none"; }}, 350);
        }}

        async function handlePointerTap(clientX, clientY) {{
          const rect = img.getBoundingClientRect();
          if (!rect.width || !rect.height || !img.naturalWidth || !img.naturalHeight) return;
          const x = Math.round(((clientX - rect.left) / rect.width) * img.naturalWidth);
          const y = Math.round(((clientY - rect.top) / rect.height) * img.naturalHeight);
          showRipple(clientX, clientY);
          setStatus(`Click (${{x}}, ${{y}})`, false);
          await postAction({{ action: "click", x, y }});
        }}

        img.addEventListener("click", (e) => {{
          e.preventDefault();
          handlePointerTap(e.clientX, e.clientY);
        }});

        async function sendType(pressEnter) {{
          const el = document.getElementById("typeInput");
          const val = el.value;
          if (!val) return;
          setStatus("Typing...", false);
          await postAction({{ action: "type", text: val, press_enter: !!pressEnter }});
          el.value = "";
        }}

        async function sendKey(key) {{
          setStatus(`Key: ${{key}}`, false);
          await postAction({{ action: "key", key }});
        }}

        async function sendScroll(dy) {{
          setStatus(dy > 0 ? "Scrolling down..." : "Scrolling up...", false);
          await postAction({{ action: "scroll", dy }});
        }}

        async function postAction(payload) {{
          try {{
            const res = await fetch(`/live_session/action?uid=${{UID}}&tab=${{TAB}}&exp=${{EXP}}&sig=${{encodeURIComponent(SIG)}}`, {{
              method: "POST",
              headers: {{ "Content-Type": "application/json" }},
              body: JSON.stringify(payload)
            }});
            if (!res.ok) setStatus("Action failed", true);
          }} catch (err) {{
            setStatus("Network error", true);
          }}
          setTimeout(refreshNow, 250);
        }}
      </script>
    </body>
    </html>
    """)


@app.get("/live_session/frame")
async def live_remote_browser_frame(uid: int, tab: int = 0, exp: int = 0, sig: str = ""):
    if not _verify_live_sig(uid, tab, exp, sig):
        raise HTTPException(status_code=403, detail="Expired")
    _, page = await _get_target_page(uid, tab)
    if not page:
        raise HTTPException(status_code=404, detail="No active page")
    jpg_bytes = await page.screenshot(type="jpeg", quality=75, full_page=False)
    return Response(content=jpg_bytes, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/live_session/action")
async def live_remote_browser_action(uid: int, request: Request, tab: int = 0, exp: int = 0, sig: str = ""):
    if not _verify_live_sig(uid, tab, exp, sig):
        raise HTTPException(status_code=403, detail="Expired")
    _, page = await _get_target_page(uid, tab)
    if not page:
        raise HTTPException(status_code=404, detail="No active page")
    body = await request.json()
    act = body.get("action")
    await page.bring_to_front()
    if act == "click":
        await page.mouse.click(float(body.get("x", 0)), float(body.get("y", 0)))
    elif act == "type":
        await page.keyboard.type(str(body.get("text", "")), delay=30)
        if body.get("press_enter"):
            await page.keyboard.press("Enter")
    elif act == "key":
        await page.keyboard.press(str(body.get("key", "Enter")))
    elif act == "scroll":
        await page.mouse.wheel(0, float(body.get("dy", 400)))
    return JSONResponse({"ok": True})


def create_upi_redirect_link(upi_uri: str, merchant: str, amount_label: str) -> str:
    """
    Signs a verified merchant UPI URI using URL-safe base64 so %20/+/encoding
    normalization by browsers or proxies can never break HMAC verification.
    """
    norm = _normalize_upi_to_standard(upi_uri) or (upi_uri or "").strip()
    expires = int(time.time()) + 900
    u_b64 = _b64url_encode(norm)
    sig = hmac.new(_hmac_secret(), f"upi:{u_b64}:{expires}".encode(), hashlib.sha256).hexdigest()
    base = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return (
        f"{base}/pay?u={u_b64}&m={quote(merchant, safe='')}"
        f"&amt={quote(amount_label, safe='')}&exp={expires}&sig={sig}"
    )


def create_open_upi_apps_link(merchant: str, amount_label: str, user_upi_hint: str = "") -> str:
    """
    Safe app-opener page for UPI Collect Request flows (never embeds a bogus self-transfer URI).
    Lets the user jump straight into GPay / PhonePe / Paytm / BHIM to approve the incoming collect request.
    """
    expires = int(time.time()) + 900
    payload = f"open:{merchant}:{amount_label}:{expires}"
    sig = hmac.new(_hmac_secret(), payload.encode(), hashlib.sha256).hexdigest()
    base = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return (
        f"{base}/open_upi?m={quote(merchant, safe='')}&amt={quote(amount_label, safe='')}"
        f"&vpa={quote(user_upi_hint, safe='')}&exp={expires}&sig={sig}"
    )


def create_train_select_link(
    user_id: int,
    train_number: str,
    train_name: str,
    dep_time: str,
    arr_time: str,
    classes: str,
    bot_username: str = "",
) -> str:
    expires = int(time.time()) + 3600
    payload = f"{user_id}:{train_number}:{expires}".encode()
    sig = hmac.new(_hmac_secret(), payload, hashlib.sha256).hexdigest()
    base = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return (
        f"{base}/select_train?uid={user_id}&tnum={quote(train_number, safe='')}&tname={quote(train_name, safe='')}"
        f"&dep={quote(dep_time, safe='')}&arr={quote(arr_time, safe='')}&cls={quote(classes, safe='')}&bot={quote(bot_username, safe='')}"
        f"&exp={expires}&sig={sig}"
    )


def _email_confirmed_pdf(to_email: str, app_password: str, trip_title: str, pdf_path: str) -> bool:
    if not to_email or not app_password or not os.path.exists(pdf_path):
        return False
    try:
        msg = EmailMessage()
        msg["Subject"] = f"Your Confirmed Trip Itinerary: {trip_title}"
        msg["From"] = to_email
        msg["To"] = to_email
        msg.set_content(
            f"Hi,\n\nAttached is your confirmed, personalized trip itinerary ({trip_title}) with all your selected transport, hotel, local transfer, and day-by-day sightseeing details.\n\n— Instinct AI Travel Planner"
        )
        with open(pdf_path, "rb") as f:
            msg.add_attachment(
                f.read(),
                maintype="application",
                subtype="pdf",
                filename=os.path.basename(pdf_path),
            )
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
            smtp.login(to_email, app_password)
            smtp.send_message(msg)
        return True
    except Exception:
        return False


def _toggle_vault_trip_option(tid: str, oid: str) -> dict | None:
    data = vault_db.get_trip_proposal(tid)
    if not data:
        return None
    proposal = data["proposal"]
    all_opts = proposal.get("options", [])
    target = next((o for o in all_opts if o["id"] == oid), None)
    if not target:
        return None

    target_cat = target.get("category")
    selected = list(data.get("selected_ids") or [])

    if oid in selected:
        selected.remove(oid)
    else:
        same_cat_ids = {o["id"] for o in all_opts if o.get("category") == target_cat}
        selected = [s for s in selected if s not in same_cat_ids]
        selected.append(oid)

    vault_db.update_trip_selections(tid, selected)
    updated = vault_db.get_trip_proposal(tid) or data
    return {
        "user_id": updated["user_id"],
        "proposal": updated["proposal"],
        "selected_ids": updated.get("selected_ids") or selected,
    }


@app.post("/trip/api/toggle")
async def trip_api_toggle(tid: str, oid: str):
    session = _toggle_vault_trip_option(tid, oid)
    if not session:
        raise HTTPException(status_code=404, detail="Session expired")
    return JSONResponse({"ok": True, "selected_ids": session["selected_ids"]})


@app.get("/oauth/google/callback", response_class=HTMLResponse)
async def google_oauth_callback(
    code: str = Query(default=""),
    state: str = Query(default=""),
    error: str = Query(default=""),
):
    if error:
        return HTMLResponse(
            content=f"""
            <html>
              <body style="font-family: -apple-system, sans-serif; max-width: 480px; margin: 60px auto; text-align: center; padding: 24px;">
                <h2 style="color: #d93025;">Google Connection Cancelled</h2>
                <p>Reason: <code>{html.escape(error)}</code></p>
                <p>You can close this window and run <b>/sync</b> in Telegram to try again.</p>
              </body>
            </html>
            """,
            status_code=400,
        )

    if not code or not state:
        return HTMLResponse(
            content="""
            <html>
              <body style="font-family: -apple-system, sans-serif; max-width: 480px; margin: 60px auto; text-align: center; padding: 24px;">
                <h2 style="color: #d93025;">Invalid OAuth Callback</h2>
                <p>Missing authorization code or state token. Please run <b>/sync</b> in Telegram again.</p>
              </body>
            </html>
            """,
            status_code=400,
        )

    try:
        uid_str, exp_str, sig = state.split(":", 2)
        user_id = int(uid_str)
        exp = int(exp_str)
    except Exception:
        return HTMLResponse(
            content="<h3>Malformed state token. Please restart from Telegram (/sync).</h3>",
            status_code=400,
        )

    if not vault_db.verify_state_token(user_id, exp, sig):
        return HTMLResponse(
            content="""
            <html>
              <body style="font-family: -apple-system, sans-serif; max-width: 480px; margin: 60px auto; text-align: center; padding: 24px;">
                <h2 style="color: #d93025;">Link Expired</h2>
                <p>This Google authorization link has expired or is invalid. Please run <b>/sync</b> in Telegram for a fresh link.</p>
              </body>
            </html>
            """,
            status_code=403,
        )

    try:
        tokens = await google_workspace.exchange_code_for_tokens(code)
        vault_db.save_vault_entry(
            user_id=user_id,
            app_name="google_oauth",
            identifier=tokens.get("email", "Google Account"),
            secret_or_pass="",
            address="Google Cloud OAuth Connected",
            upi_pref="Google Workspace API",
            extra={
                "access_token": tokens.get("access_token", ""),
                "refresh_token": tokens.get("refresh_token", ""),
            },
        )
    except Exception as e:
        return HTMLResponse(
            content=f"""
            <html>
              <body style="font-family: -apple-system, sans-serif; max-width: 480px; margin: 60px auto; text-align: center; padding: 24px;">
                <h2 style="color: #d93025;">Token Exchange Failed</h2>
                <p>{html.escape(str(e))}</p>
                <p>Check that your <code>GOOGLE_REDIRECT_URI</code> in Google Cloud Console matches your <code>.env</code>.</p>
              </body>
            </html>
            """,
            status_code=500,
        )

    return HTMLResponse(
        content="""
        <html>
          <body style="font-family: -apple-system, sans-serif; max-width: 480px; margin: 60px auto; text-align: center; padding: 24px;">
            <h2 style="color: #188038;">✓ Google Workspace Connected</h2>
            <p>Your Gmail and Calendar tokens have been encrypted and saved to your Vault.</p>
            <p>You can close this tab and return to <b>Telegram</b> — run <b>/sync</b> anytime to pull your latest travel bookings & events.</p>
          </body>
        </html>
        """,
        status_code=200,
    )


@app.get("/trip/view", response_class=HTMLResponse)
async def trip_instinct_web_itinerary(tid: str):
    session = vault_db.get_trip_proposal(tid)
    if not session:
        return HTMLResponse("<h3>Trip session expired. Request a new itinerary in Telegram.</h3>", status_code=404)
    proposal = await enrich_hotel_photos(session["proposal"])
    return HTMLResponse(render_interactive_trip_html(tid, proposal, selected_ids=session.get("selected_ids") or []))


async def _process_trip_finalize(tid: str, selected_ids: list[str] | None = None) -> dict | None:
    data = vault_db.get_trip_proposal(tid)
    if not data:
        return None

    if selected_ids:
        deduped = list(dict.fromkeys([s for s in selected_ids if s]))
        vault_db.update_trip_selections(tid, deduped)
        data = vault_db.get_trip_proposal(tid) or data

    user_id = data["user_id"]
    proposal = data["proposal"]
    selected_ids = data.get("selected_ids") or []

    category_order = ["outbound", "hotel", "local_cab", "return"]
    all_opts = proposal.get("options", [])
    chosen_opts = []

    for cat in category_order:
        match = next((o for o in all_opts if o["id"] in selected_ids and o.get("category") == cat), None)
        if not match:
            match = next((o for o in all_opts if o.get("category") == cat), None)
        if match:
            chosen_opts.append(match)

    vault_db.mark_trip_finalized(tid)
    confirmed_pdf = build_confirmed_trip_pdf(user_id, tid, proposal, [o["id"] for o in chosen_opts])

    vault = vault_db.get_vault_entries(user_id, mask=False)
    gmail_cred = vault.get("gmail") or {}
    user_email = gmail_cred.get("identifier", "")
    app_pass = gmail_cred.get("secret", "")
    emailed = _email_confirmed_pdf(user_email, app_pass, proposal.get("trip_title", "Trip Plan"), confirmed_pdf)

    summary_bullets = "\n".join(
        f"{idx}. <b>{html.escape(o['category'].replace('_', ' ').title())}:</b> "
        f"{html.escape(str(o.get('title', '')))} ({html.escape(str(o.get('price_label', '')))})"
        for idx, o in enumerate(chosen_opts, start=1)
    )

    inline_buttons = [
        [{
            "text": f"⚡ Auto-Fill All {len(chosen_opts)} Segments on MakeMyTrip",
            "callback_data": f"autofill_all_{tid}",
        }]
    ]

    email_note = (
        f"Summary PDF also emailed to <b>{html.escape(user_email)}</b>."
        if emailed else "Tip: Save your <b>Traveler Profile</b> in /vault if you haven't yet so name, phone & email auto-populate."
    )

    msg_text = (
        f"<b>All {len(chosen_opts)} Selections Locked! Ready for 1-Tap Batch Checkout</b>\n\n"
        f"{summary_bullets}\n\n"
        "Tap the button below to launch Chrome and <b>auto-fill all segments on MakeMyTrip in separate tabs</b>, "
        "stopping right at the <b>final Pay page</b> on each tab (with a Live Remote Browser link for Safari/mobile):\n\n"
        f"{email_note}"
    )

    if BOT_TOKEN:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                json={
                    "chat_id": str(user_id),
                    "text": msg_text,
                    "parse_mode": "HTML",
                    "reply_markup": {"inline_keyboard": inline_buttons},
                },
            )
            if resp.status_code != 200:
                print(f"[vault_server] sendMessage failed ({resp.status_code}): {resp.text[:200]}")
            if os.path.exists(confirmed_pdf):
                with open(confirmed_pdf, "rb") as f:
                    await client.post(
                        f"https://api.telegram.org/bot{BOT_TOKEN}/sendDocument",
                        data={
                            "chat_id": str(user_id),
                            "caption": "Reference Itinerary Summary.",
                        },
                        files={"document": (os.path.basename(confirmed_pdf), f, "application/pdf")},
                    )

    return {"ok": True, "count": len(chosen_opts), "selected_ids": [o["id"] for o in chosen_opts]}


@app.post("/trip/finalize")
async def trip_finalize_post(request: Request):
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    tid = (body.get("tid") or "").strip()
    selected_ids = body.get("selected_ids") or []
    if not tid:
        raise HTTPException(status_code=400, detail="Missing trip ID")
    result = await _process_trip_finalize(tid, selected_ids)
    if not result:
        raise HTTPException(status_code=404, detail="Trip session expired")
    return JSONResponse(result)


@app.get("/trip/finalize", response_class=HTMLResponse)
async def trip_finalize(tid: str):
    result = await _process_trip_finalize(tid)
    if not result:
        return HTMLResponse("<h3>Trip session expired. Please request a new itinerary in Telegram.</h3>", status_code=404)
    return HTMLResponse("""
    <html>
    <head>
      <meta http-equiv="refresh" content="1; url=tg://resolve" />
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <title>Ready for Batch Auto-Fill</title>
    </head>
    <body style="font-family:-apple-system,sans-serif;max-width:480px;margin:36px auto;padding:18px;background:#FAF8F5;color:#1F1E1C;text-align:center;">
        <div style="background:#FFF;border:1px solid #E2DDD5;border-radius:14px;padding:24px;box-shadow:0 4px 14px rgba(0,0,0,0.05);">
            <h2 style="color:#1A7F5A;margin-top:0;">✓ Choices Locked & Sent to Telegram!</h2>
            <p style="font-size:14px;">Tap <strong>Auto-Fill All Segments on MakeMyTrip</strong> in Telegram to populate every booking form up to the final Pay page.</p>
            <a href="tg://resolve" style="display:inline-block;margin-top:12px;background:#1F1E1C;color:#FFF;padding:12px 24px;border-radius:24px;text-decoration:none;font-weight:700;">Return to Telegram →</a>
        </div>
        <script>setTimeout(function() { window.location.href = "tg://resolve"; }, 800);</script>
    </body>
    </html>
    """)


@app.get("/select_train", response_class=HTMLResponse)
async def select_train_from_pdf(
    uid: int,
    tnum: str,
    tname: str,
    dep: str = "",
    arr: str = "",
    cls: str = "",
    bot: str = "",
    exp: int = 0,
    sig: str = "",
):
    if int(time.time()) > int(exp):
        raise HTTPException(status_code=403, detail="Train selection link expired.")
    expected = hmac.new(_hmac_secret(), f"{uid}:{tnum}:{exp}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig or ""):
        raise HTTPException(status_code=403, detail="Invalid train selection signature.")

    vault_db.save_selected_train(
        uid,
        {
            "train_number": tnum,
            "train_name": tname,
            "departure_time": dep,
            "arrival_time": arr,
            "classes_and_fares": cls,
        },
    )

    safe_bot = "".join(ch for ch in bot if ch.isalnum() or ch == "_")
    tg_deep_link = f"https://t.me/{safe_bot}?start=train_{quote(tnum, safe='')}" if safe_bot else "tg://resolve"

    return HTMLResponse(f"""
    <html>
    <head>
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <title>Train #{html.escape(tnum)} Selected</title>
      <style>
        body {{ font-family: -apple-system, sans-serif; max-width: 460px; margin: 2.5rem auto; padding: 1rem; text-align: center; background: #f4f6fb; }}
        .card {{ background: #fff; border: 1px solid #dbeafe; border-radius: 16px; padding: 26px; box-shadow: 0 4px 16px rgba(15,23,42,0.08); }}
        .badge {{ background: #dcfce7; color: #166534; padding: 6px 12px; border-radius: 999px; font-weight: 700; font-size: 13px; display: inline-block; margin-bottom: 12px; }}
        .btn {{ display: block; width: 100%; padding: 14px; margin-top: 18px; border-radius: 12px; background: #1d4ed8; color: #fff; text-decoration: none; font-weight: 700; font-size: 16px; box-sizing: border-box; }}
      </style>
    </head>
    <body>
      <div class="card">
        <div class="badge">Choice Locked • Passed to Telegram</div>
        <h2 style="margin:6px 0;">#{html.escape(tnum)} — {html.escape(tname)}</h2>
        <p style="color:#475569;font-size:14px;">Departure: <b>{html.escape(dep)}</b> • Arrival: <b>{html.escape(arr)}</b></p>
        <p style="color:#64748b;font-size:13px;">Classes: {html.escape(cls)}</p>
        <a class="btn" href="{html.escape(tg_deep_link, quote=True)}">Return to Telegram & Proceed to MakeMyTrip Railways</a>
      </div>
      <script>
        setTimeout(function() {{ window.location.href = {json.dumps(tg_deep_link)}; }}, 900);
      </script>
    </body>
    </html>
    """)


def _render_vault_page(uid: int, exp: int, sig: str, banner: str = "", is_warn: bool = False) -> str:
    entries = vault_db.get_vault_entries(uid, mask=True)
    saved_rows = "".join(
        f"<tr><td><b>{html.escape(svc.upper())}</b></td>"
        f"<td>{html.escape(d['identifier'] or '-')}</td>"
        f"<td>{html.escape(d['upi_id'] or '-')}</td>"
        f"<td>{html.escape(d['address'] or '-')}</td></tr>"
        for svc, d in entries.items()
    ) or "<tr><td colspan='4' style='color:#6b7280;'>No accounts saved yet. Add your Traveler Profile, Grocery Apps, UPI ID, or MakeMyTrip below!</td></tr>"

    bg = "#fef3c7" if is_warn else "#dcfce7"
    fg = "#92400e" if is_warn else "#166534"
    banner_html = (
        f"<div style='background:{bg};color:{fg};padding:12px;border-radius:10px;margin-bottom:16px;font-weight:600;'>{html.escape(banner)}</div>"
        if banner else ""
    )

    return f"""
    <html>
    <head>
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <title>Instinct AI — Encrypted Single-Roof Vault</title>
      <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; max-width: 660px; margin: 1.5rem auto; padding: 1rem; background: #f9fafb; color: #111827; }}
        .card {{ background: #fff; border: 1px solid #e5e7eb; border-radius: 14px; padding: 20px; margin-bottom: 16px; box-shadow: 0 2px 8px rgba(0,0,0,0.04); }}
        label {{ display: block; font-size: 13px; font-weight: 600; margin-top: 10px; color: #374151; }}
        input, select, textarea {{ width: 100%; padding: 10px; margin-top: 4px; border: 1px solid #d1d5db; border-radius: 8px; font-size: 14px; box-sizing: border-box; }}
        button {{ background: #111827; color: #fff; border: none; padding: 12px 18px; border-radius: 10px; font-weight: 700; font-size: 15px; margin-top: 14px; width: 100%; cursor: pointer; }}
        table {{ width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }}
        th, td {{ border-bottom: 1px solid #e5e7eb; padding: 8px; text-align: left; word-break: break-word; }}
      </style>
    </head>
    <body>
      <div class="card">
        <h2 style="margin-top:0;">Instinct AI — Encrypted Vault</h2>
        <p style="font-size:13px;color:#4b5563;">Store your <b>Traveler Profile</b>, <b>Grocery Apps</b> (Blinkit / Zepto / Instamart / BigBasket), <b>UPI ID</b> & <b>MakeMyTrip</b> login once so the agent auto-fills everything up to the Pay screen.</p>
        {banner_html}
        <form method="post" action="/vault/save">
          <input type="hidden" name="uid" value="{int(uid)}">
          <input type="hidden" name="exp" value="{int(exp)}">
          <input type="hidden" name="sig" value="{html.escape(sig, quote=True)}">

          <label for="service">Service / Profile Type</label>
          <select id="service" name="service" onchange="updateFieldHints(this.value)">
            <option value="traveler_profile">Traveler Profile (Name, Phone, Email, Age/Gender)</option>
            <option value="blinkit">Blinkit (Groceries — Phone + Delivery Address)</option>
            <option value="zepto">Zepto (Groceries — Phone + Delivery Address)</option>
            <option value="instamart">Swiggy Instamart (Groceries — Phone + Delivery Address)</option>
            <option value="bigbasket">BigBasket (Groceries — Phone + Delivery Address)</option>
            <option value="upi">Default UPI ID (e.g. name@okicici / name@ybl)</option>
            <option value="makemytrip">MakeMyTrip (Flights, Hotels, Trains, Buses, Cabs)</option>
            <option value="gmail">Gmail (Itineraries, Price Alerts & Refund Autopilot)</option>
            <option value="custom">Other / Custom Website...</option>
          </select>

          <div id="custom-site-wrap" style="display: none; margin-top: 10px;">
            <label for="custom_site">Website Name (required)</label>
            <input type="text" id="custom_site" name="custom_site" placeholder="Enter website name (e.g. amazon)"/>
          </div>

          <label id="lbl-id" for="identifier">Full Name (for Traveler Profile)</label>
          <input type="text" id="identifier" name="identifier" placeholder="e.g. Akhilesh Sharma">

          <label id="lbl-sec" for="secret">Phone Number (for Traveler Profile)</label>
          <input type="password" id="secret" name="secret" placeholder="10-digit mobile number">

          <label id="lbl-upi" for="upi_id">Email (for Traveler Profile)</label>
          <input type="text" id="upi_id" name="upi_id" placeholder="e.g. you@gmail.com">

          <label id="lbl-addr" for="address">Age | Gender | State (optional)</label>
          <textarea id="address" name="address" rows="2" placeholder="e.g. Akhilesh Sharma | 24 | Male | Madhya Pradesh"></textarea>

          <button type="submit">Save to Vault & Add Another</button>
        </form>
      </div>

      <div class="card">
        <h3 style="margin-top:0;">Saved Services in Your Vault</h3>
        <table>
          <thead><tr><th>Service</th><th>Name / Phone / Login ID</th><th>Email / UPI</th><th>Details / Address</th></tr></thead>
          <tbody>{saved_rows}</tbody>
        </table>
      </div>

      <script>
        const HINTS = {{
          traveler_profile: ["Full Name", "e.g. Akhilesh Sharma", "Mobile Phone Number", "10-digit mobile number", "Email Address (NOT UPI ID)", "e.g. you@gmail.com", "Age | Gender | State", "Akhilesh Sharma | 24 | Male | Madhya Pradesh"],
          blinkit: ["10-digit Mobile Number for OTP Login", "e.g. 9876543210", "Password (leave blank for OTP apps)", "Leave blank", "UPI ID (optional)", "e.g. name@okicici", "Full Delivery Address / Area / Pincode", "Hostel/Flat No, Area, City, Pincode"],
          zepto: ["10-digit Mobile Number for OTP Login", "e.g. 9876543210", "Password (leave blank for OTP apps)", "Leave blank", "UPI ID (optional)", "e.g. name@okicici", "Full Delivery Address / Area / Pincode", "Hostel/Flat No, Area, City, Pincode"],
          instamart: ["10-digit Mobile Number for OTP Login", "e.g. 9876543210", "Password (leave blank for OTP apps)", "Leave blank", "UPI ID (optional)", "e.g. name@okicici", "Full Delivery Address / Area / Pincode", "Hostel/Flat No, Area, City, Pincode"],
          bigbasket: ["10-digit Mobile Number / Email", "e.g. 9876543210", "Password (leave blank for OTP apps)", "Leave blank", "UPI ID (optional)", "e.g. name@okicici", "Full Delivery Address / Area / Pincode", "Hostel/Flat No, Area, City, Pincode"],
          upi: ["Label (optional)", "e.g. personal_upi", "Leave blank", "Not needed", "Your UPI ID (NOT email!)", "e.g. name@okicici or 9876543210@ybl", "Notes (optional)", "GPay / PhonePe / Paytm"],
          makemytrip: ["Registered Phone or Email", "e.g. 9876543210 or you@gmail.com", "Password (leave blank if OTP login)", "Password or leave blank", "UPI ID (optional)", "e.g. name@okicici", "Notes (optional)", "Preferred berth/seat"],
          gmail: ["Gmail Address", "e.g. you@gmail.com", "Gmail App Password", "16-char Google App Password", "Leave blank", "Not needed", "Notes (optional)", "Used for itinerary emails & refund scan"],
          custom: ["Phone / Email / Username", "Login identifier", "Password (optional)", "Password or leave blank", "UPI ID (optional)", "e.g. name@okicici", "Delivery Address / Notes", "Optional address"]
        }};

        function updateFieldHints(val) {{
          const wrap = document.getElementById("custom-site-wrap");
          const input = document.getElementById("custom_site");
          if (val === "custom") {{
            wrap.style.display = "block";
            input.required = true;
            input.focus();
          }} else {{
            wrap.style.display = "none";
            input.required = false;
            input.value = "";
          }}
          const h = HINTS[val] || HINTS.custom;
          document.getElementById("lbl-id").textContent = h[0];
          document.getElementById("identifier").placeholder = h[1];
          document.getElementById("lbl-sec").textContent = h[2];
          document.getElementById("secret").placeholder = h[3];
          document.getElementById("lbl-upi").textContent = h[4];
          document.getElementById("upi_id").placeholder = h[5];
          document.getElementById("lbl-addr").textContent = h[6];
          document.getElementById("address").placeholder = h[7];
        }}
        updateFieldHints(document.getElementById("service").value);
      </script>
    </body>
    </html>
    """


@app.get("/vault", response_class=HTMLResponse)
async def vault_page(uid: int, exp: int, sig: str):
    if not vault_db.verify_vault_token(uid, exp, sig):
        raise HTTPException(status_code=403, detail="Vault link expired or invalid. Run /vault in Telegram.")
    return _render_vault_page(uid, exp, sig)


@app.post("/vault/save", response_class=HTMLResponse)
async def vault_save(
    uid: int = Form(...),
    exp: int = Form(...),
    sig: str = Form(...),
    service: str = Form(...),
    custom_site: str = Form(""),
    identifier: str = Form(""),
    secret: str = Form(""),
    upi_id: str = Form(""),
    address: str = Form(""),
):
    if not vault_db.verify_vault_token(uid, exp, sig):
        raise HTTPException(status_code=403, detail="Vault session expired.")
    effective_service = (
        custom_site.strip().lower().replace(" ", "_")
        if service == "custom" and custom_site.strip()
        else service.strip().lower()
    )

    if effective_service == "upi":
        candidate = (upi_id or identifier).strip().lower()
        if not vault_db.validate_upi_id(candidate):
            return _render_vault_page(
                uid, exp, sig,
                banner=f"'{candidate}' doesn't look like a valid UPI ID (use e.g. name@okicici, 9876543210@ybl — not an email like @gmail.com).",
                is_warn=True,
            )
        upi_id = candidate
        identifier = identifier.strip() or "personal_upi"

    vault_db.save_vault_entry(uid, effective_service, identifier, secret, address, upi_id)
    return _render_vault_page(uid, exp, sig, banner=f"Saved {effective_service.upper()}! Add another below or return to Telegram.")


@app.get("/pay", response_class=HTMLResponse)
async def one_tap_upi_launcher(
    request: Request,
    u: str = Query(default=""),
    uri: str = Query(default=""),
    m: str = Query(default="Merchant"),
    amt: str = Query(default="See Checkout"),
    exp: int = Query(default=0),
    sig: str = Query(default=""),
):
    try:
        if int(time.time()) > int(exp):
            raise HTTPException(status_code=403, detail="Payment link expired.")
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid expiry.")

    if u:
        expected = hmac.new(_hmac_secret(), f"upi:{u}:{exp}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig or ""):
            raise HTTPException(status_code=403, detail="Tampered payment link.")
        try:
            raw_uri = _b64url_decode(u)
        except Exception:
            raise HTTPException(status_code=400, detail="Malformed payment payload.")
    else:
        # Backward compatibility for legacy links
        expected = hmac.new(_hmac_secret(), f"{uri}:{exp}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, sig or ""):
            raise HTTPException(status_code=403, detail="Tampered payment link.")
        raw_uri = uri

    std_upi_uri = _normalize_upi_to_standard(raw_uri)
    if not std_upi_uri:
        raise HTTPException(status_code=400, detail="Unsupported or unsafe payment URI scheme.")

    query_part = std_upi_uri.split("?", 1)[1]
    qs = parse_qs(query_part, keep_blank_values=False)
    payee_vpa = (qs.get("pa") or [""])[0].strip()
    payee_name = (qs.get("pn") or [m])[0].strip() or m
    am_val = (qs.get("am") or [""])[0].strip()

    if not payee_vpa:
        raise HTTPException(status_code=400, detail="Payment link is missing the merchant UPI ID (pa).")

    display_amt = amt if (amt and "see checkout" not in amt.lower()) else (f"₹{am_val}" if am_val else "Enter Amount")

    ua = (request.headers.get("user-agent") or "").lower()
    is_android = "android" in ua

    # Android Intent links reliably trigger specific apps even inside Telegram's WebView
    gpay_href = (
        f"intent://pay?{query_part}#Intent;scheme=upi;package=com.google.android.apps.nbu.paisa.user;end"
        if is_android else f"tez://upi/pay?{query_part}"
    )
    phonepe_href = (
        f"intent://pay?{query_part}#Intent;scheme=upi;package=com.phonepe.app;end"
        if is_android else f"phonepe://pay?{query_part}"
    )
    paytm_href = (
        f"intent://pay?{query_part}#Intent;scheme=upi;package=net.one97.paytm;end"
        if is_android else f"paytmmp://pay?{query_part}"
    )
    bhim_href = (
        f"intent://pay?{query_part}#Intent;scheme=upi;package=in.org.npci.upiapp;end"
        if is_android else f"bhim://upi/pay?{query_part}"
    )

    qr_src = _qr_data_url(std_upi_uri)
    qr_html = (
        f'<div class="qr-wrap"><img src="{qr_src}" alt="UPI QR Code"/><div class="qr-cap">Or scan with any UPI app on desktop / another phone</div></div>'
        if qr_src else ""
    )

    return HTMLResponse(f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
      <meta charset="utf-8"/>
      <meta name="viewport" content="width=device-width, initial-scale=1"/>
      <title>Pay {html.escape(m)}</title>
      <style>
        body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; max-width: 460px; margin: 1.5rem auto; padding: 1rem; text-align: center; background: #f3f4f6; color: #111827; }}
        .box {{ background: #fff; border: 1px solid #e5e7eb; border-radius: 18px; padding: 24px; box-shadow: 0 6px 20px rgba(0,0,0,0.06); }}
        .btn {{ display: block; width: 100%; padding: 14px; margin: 10px 0; border-radius: 12px; text-decoration: none; font-weight: 700; font-size: 15.5px; color: #fff; box-sizing: border-box; border: none; cursor: pointer; }}
        .gpay {{ background: #1a73e8; }}
        .phonepe {{ background: #5f259f; }}
        .paytm {{ background: #00baf2; }}
        .bhim {{ background: #f97316; }}
        .upi {{ background: #111827; }}
        .copy {{ background: #f3f4f6; color: #111827; border: 1px solid #d1d5db; font-size: 13.5px; padding: 10px; }}
        .badge {{ background: #dcfce7; color: #166534; padding: 6px 12px; border-radius: 999px; font-size: 12.5px; font-weight: 700; display: inline-block; margin-bottom: 10px; }}
        .vpa {{ font-family: ui-monospace, SFMono-Regular, monospace; font-size: 13px; color: #374151; background: #f9fafb; border: 1px solid #e5e7eb; border-radius: 8px; padding: 8px 10px; margin: 10px 0 18px; word-break: break-all; }}
        .qr-wrap {{ margin-top: 18px; padding-top: 16px; border-top: 1px solid #e5e7eb; }}
        .qr-wrap img {{ width: 200px; height: 200px; border-radius: 10px; border: 1px solid #e5e7eb; }}
        .qr-cap {{ font-size: 12px; color: #6b7280; margin-top: 6px; }}
        #copied {{ font-size: 12px; color: #16a34a; min-height: 16px; margin-top: 4px; }}
      </style>
    </head>
    <body>
      <div class="box">
        <div class="badge">Verified UPI Intent • {html.escape(m)}</div>
        <h2 style="margin: 6px 0 4px;">Pay {html.escape(display_amt)}</h2>
        <div style="font-size:13px;color:#4b5563;">To: <b>{html.escape(payee_name)}</b></div>
        <div class="vpa">{html.escape(payee_vpa)}</div>

        <a class="btn gpay" href="{html.escape(gpay_href, quote=True)}">Pay {html.escape(display_amt)} with Google Pay</a>
        <a class="btn phonepe" href="{html.escape(phonepe_href, quote=True)}">Pay {html.escape(display_amt)} with PhonePe</a>
        <a class="btn paytm" href="{html.escape(paytm_href, quote=True)}">Pay {html.escape(display_amt)} with Paytm</a>
        <a class="btn bhim" href="{html.escape(bhim_href, quote=True)}">Pay {html.escape(display_amt)} with BHIM</a>
        <a class="btn upi" href="{html.escape(std_upi_uri, quote=True)}">Choose Any Installed UPI App</a>

        <button class="btn copy" type="button" onclick="copyText({json.dumps(payee_vpa)}, 'Copied UPI ID!')">Copy Merchant UPI ID</button>
        <div id="copied"></div>
        {qr_html}
      </div>
      <script>
        async function copyText(txt, msg) {{
          try {{
            await navigator.clipboard.writeText(txt);
            document.getElementById('copied').textContent = msg;
          }} catch (e) {{
            document.getElementById('copied').textContent = 'Copy manually: ' + txt;
          }}
        }}
      </script>
    </body>
    </html>
    """)


@app.get("/open_upi", response_class=HTMLResponse)
async def open_upi_apps_page(
    request: Request,
    m: str = Query(default="Store"),
    amt: str = Query(default="See Checkout"),
    vpa: str = Query(default=""),
    exp: int = Query(default=0),
    sig: str = Query(default=""),
):
    try:
        if int(time.time()) > int(exp):
            raise HTTPException(status_code=403, detail="Link expired.")
    except ValueError:
        raise HTTPException(status_code=403, detail="Invalid expiry.")

    expected = hmac.new(_hmac_secret(), f"open:{m}:{amt}:{exp}".encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig or ""):
        raise HTTPException(status_code=403, detail="Invalid signature.")

    ua = (request.headers.get("user-agent") or "").lower()
    is_android = "android" in ua

    gpay_open = "intent://#Intent;package=com.google.android.apps.nbu.paisa.user;end" if is_android else "tez://"
    phonepe_open = "intent://#Intent;package=com.phonepe.app;end" if is_android else "phonepe://"
    paytm_open = "intent://#Intent;package=net.one97.paytm;end" if is_android else "paytmmp://"
    bhim_open = "intent://#Intent;package=in.org.npci.upiapp;end" if is_android else "bhim://"

    vpa_note = f"<p style='font-size:13px;color:#374151;'>Pre-filled collect UPI ID: <code>{html.escape(vpa)}</code></p>" if vpa else ""

    return HTMLResponse(f"""
    <!DOCTYPE html>
    <html lang="en">
    <head>
      <meta charset="utf-8"/>
      <meta name="viewport" content="width=device-width, initial-scale=1"/>
      <title>Open Your UPI App — {html.escape(m)}</title>
      <style>
        body {{ font-family: -apple-system, sans-serif; max-width: 440px; margin: 2rem auto; padding: 1rem; text-align: center; background: #f3f4f6; color: #111827; }}
        .box {{ background: #fff; border: 1px solid #e5e7eb; border-radius: 16px; padding: 24px; box-shadow: 0 4px 14px rgba(0,0,0,0.06); }}
        .btn {{ display: block; width: 100%; padding: 14px; margin: 10px 0; border-radius: 12px; text-decoration: none; font-weight: 700; font-size: 15px; color: #fff; box-sizing: border-box; }}
        .gpay {{ background: #1a73e8; }}
        .phonepe {{ background: #5f259f; }}
        .paytm {{ background: #00baf2; }}
        .bhim {{ background: #f97316; }}
        .note {{ background: #fef3c7; color: #92400e; padding: 10px 12px; border-radius: 10px; font-size: 13px; margin-bottom: 14px; text-align: left; }}
      </style>
    </head>
    <body>
      <div class="box">
        <h2 style="margin-top:0;">Approve {html.escape(m)} Payment ({html.escape(amt)})</h2>
        <div class="note">{html.escape(m)} sent (or will send after tapping Verify & Pay on the Live Checkout page) a UPI collect request. Open your UPI app below to approve it safely.</div>
        {vpa_note}
        <a class="btn gpay" href="{html.escape(gpay_open, quote=True)}">Open Google Pay</a>
        <a class="btn phonepe" href="{html.escape(phonepe_open, quote=True)}">Open PhonePe</a>
        <a class="btn paytm" href="{html.escape(paytm_open, quote=True)}">Open Paytm</a>
        <a class="btn bhim" href="{html.escape(bhim_open, quote=True)}">Open BHIM</a>
      </div>
    </body>
    </html>
    """)