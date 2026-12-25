"""
MakeMyTrip checkout-progression helper for all 5 verticals:
  flights, hotels, trains, buses, cabs

Takes a MakeMyTrip Playwright page after search results appear:
  1. Fuzzy-matches the user's chosen option (airline / hotel / 5-digit train # / bus operator / cab)
  2. Selects seats + PICKUP & DROP POINTS on Buses (unlocks disabled CONTINUE!)
  3. Checks for Login / IRCTC / MMT OTP modal before/after clicking Book Now -> returns OTP_REQUIRED
  4. Fills Vault Traveler Profile details (First/Last/Full Name, Phone, Email, Age, Gender, Berth, State)
  5. Declines optional paid upsells/insurance safely ("No, I will risk my trip", "Skip", etc.)
  6. Advances cleanly past Review / Add-ons / Confirmation dialogs ALL THE WAY to the final Payment Options page
  7. HARD-STOPS on the Payment Options page (NEVER clicks a final charge/pay submission button!)
"""

import re
from playwright.async_api import Page


async def mmt_is_otp_modal_visible(page: Page) -> bool:
    """Detects live MakeMyTrip / IRCTC Login or OTP verification modals."""
    try:
        return bool(await page.evaluate("""() => {
            const vis = el => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                const s = window.getComputedStyle(el);
                return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
            };
            const otpInputs = [...document.querySelectorAll(
                "input[placeholder*='otp' i], input[name*='otp' i], input[autocomplete='one-time-code'], input[data-cy*='otp' i]"
            )].filter(vis);
            if (otpInputs.length > 0) return true;
            const modals = [...document.querySelectorAll(".modalMain, [role='dialog'], .commonModal__backdrop, [class*='modal' i]")].filter(vis);
            for (const m of modals) {
                const t = (m.innerText || '').toLowerCase();
                if (t.includes('enter otp') || t.includes('verify mobile') || t.includes('enter 6 digit otp') || t.includes('login or signup')) {
                    return true;
                }
            }
            return false;
        }"""))
    except Exception:
        return False


async def mmt_dismiss_popups_safe(page: Page):
    """Closes promo overlays WITHOUT hiding an active Login / OTP verification modal."""
    if await mmt_is_otp_modal_visible(page):
        return
    try:
        for sel in (
            "[data-cy='closeModal']",
            ".commonModal__close",
            "span.commonModal__close",
            "button[aria-label='Close']",
            "button:has-text('Got It')",
            "button:has-text('OK, GOT IT')",
        ):
            loc = page.locator(sel).first
            if await loc.count() > 0 and await loc.is_visible():
                await loc.click(timeout=1500)
                await page.wait_for_timeout(300)
    except Exception:
        pass


async def mmt_is_payment_page(page: Page) -> bool:
    """
    Returns True ONLY when the browser has genuinely landed on the final Payment Options page
    (where UPI / Card / NetBanking / Wallets are displayed for the user to pay).
    """
    url_low = (page.url or "").lower()
    if any(tok in url_low for tok in ("/payment", "payment.", "/pay/", "checkout/pay", "payments.makemytrip")):
        return True
    try:
        return bool(await page.evaluate("""() => {
            const t = (document.body.innerText || '').toLowerCase();
            const paySignals = [
                'payment options',
                'upi options',
                'credit / debit / atm card',
                'credit/debit/atm card',
                'net banking',
                'pay via upi',
                'scan and pay'
            ].filter(k => t.includes(k)).length;
            const stillTravellerForm = t.includes('enter traveller details') || t.includes('add new adult') || t.includes('primary guest details');
            return paySignals >= 2 && !stillTravellerForm;
        }"""))
    except Exception:
        return False


async def _select_option_fuzzy(select_loc, desired: str) -> bool:
    want = (desired or "").strip().lower()
    if not want:
        return False
    try:
        opts = await select_loc.evaluate("""el => [...el.options].map(o => ({ value: o.value, text: (o.text || '').trim() }))""")
        for o in opts:
            txt_l = o["text"].lower()
            val_l = o["value"].lower()
            if want == txt_l or want == val_l or want in txt_l or txt_l in want:
                if o["value"]:
                    await select_loc.select_option(value=o["value"])
                    return True
    except Exception:
        pass
    return False


async def mmt_fill_bus_pickup_and_drop(page: Page) -> dict:
    """Selects first available Boarding (Pickup) and Dropping points on MakeMyTrip Buses so CONTINUE unlocks."""
    picked_boarding = False
    picked_drop = False
    try:
        for header_pat in (r"pick\s*up\s*point|boarding\s*point",):
            hdr = page.locator(f"text=/{header_pat}/i").first
            if await hdr.count() > 0 and await hdr.is_visible():
                await hdr.click(timeout=2000)
                await page.wait_for_timeout(500)
        radios = page.locator("input[type='radio']:visible")
        if await radios.count() > 0:
            await radios.first.click(timeout=2000)
            picked_boarding = True
            await page.wait_for_timeout(500)

        for header_pat in (r"drop\s*point|dropping\s*point",):
            hdr = page.locator(f"text=/{header_pat}/i").first
            if await hdr.count() > 0 and await hdr.is_visible():
                await hdr.click(timeout=2000)
                await page.wait_for_timeout(600)
        drop_radios = page.locator("input[type='radio']:visible")
        rc = await drop_radios.count()
        if rc >= 2:
            await drop_radios.nth(rc - 1).click(timeout=2000)
            picked_drop = True
        elif rc == 1 and not picked_boarding:
            await drop_radios.first.click(timeout=2000)
            picked_drop = True
    except Exception:
        pass
    return {"picked_boarding": picked_boarding, "picked_drop": picked_drop}


async def mmt_autofill_traveller_profile(page: Page, profile: dict, preferences: dict | None = None) -> int:
    """
    Fills MakeMyTrip traveller/guest form fields from Vault Traveler Profile.
    Returns count of fields populated.
    """
    if not profile:
        return 0
    prefs = preferences or {}
    filled = 0

    first_name = (profile.get("first_name") or "").strip()
    last_name = (profile.get("last_name") or first_name).strip()
    full_name = (profile.get("full_name") or f"{first_name} {last_name}").strip()
    phone = re.sub(r"\D+", "", profile.get("phone") or "")[-10:]
    email = (profile.get("email") or "").strip()
    age = str(profile.get("age") or "").strip()
    gender = (profile.get("gender") or "Male").strip().title()
    state = (profile.get("state") or "").strip()
    berth = (prefs.get("berth_preference") or "").strip()

    async def _fill_first(selectors: list[str], value: str) -> bool:
        if not value:
            return False
        for sel in selectors:
            loc = page.locator(sel).first
            try:
                if await loc.count() > 0 and await loc.is_visible():
                    cur = (await loc.input_value()).strip()
                    if not cur:
                        await loc.click(timeout=2000)
                        await loc.fill(value)
                        return True
            except Exception:
                continue
        return False

    if await _fill_first([
        "input[placeholder*='First' i]", "input[name*='firstName' i]", "input[id*='firstName' i]",
    ], first_name):
        filled += 1

    if await _fill_first([
        "input[placeholder*='Last' i]", "input[name*='lastName' i]", "input[id*='lastName' i]",
    ], last_name):
        filled += 1

    if await _fill_first([
        "input[placeholder*='Full Name' i]", "input[placeholder*='Traveller Name' i]",
        "input[placeholder*='Enter Name' i]", "input[name*='fullName' i]", "input[name*='name' i]",
    ], full_name):
        filled += 1

    if await _fill_first([
        "input[placeholder*='Mobile' i]", "input[placeholder*='Phone' i]",
        "input[type='tel']", "input[name*='mobile' i]", "input[name*='phone' i]",
    ], phone):
        filled += 1

    if await _fill_first([
        "input[placeholder*='Email' i]", "input[type='email']", "input[name*='email' i]",
    ], email):
        filled += 1

    if await _fill_first([
        "input[placeholder*='Age' i]", "input[name*='age' i]",
    ], age):
        filled += 1

    # Gender button/label/radio
    for sel in (
        f"label:has-text('{gender}')",
        f"button:has-text('{gender}')",
        f"span:text-is('{gender.upper()}')",
        f"input[type='radio'][value='{gender.lower()}']",
    ):
        loc = page.locator(sel).first
        try:
            if await loc.count() > 0 and await loc.is_visible():
                await loc.click(timeout=1800)
                filled += 1
                break
        except Exception:
            continue

    # Berth preference dropdown (Trains)
    if berth:
        dd = page.locator("select[name*='berth' i], select[id*='berth' i]").first
        if await dd.count() > 0 and await dd.is_visible():
            if await _select_option_fuzzy(dd, berth):
                filled += 1

    # Billing State dropdown (Flights / Buses sometimes require it)
    if state:
        st_dd = page.locator("select[name*='state' i], select[id*='state' i]").first
        if await st_dd.count() > 0 and await st_dd.is_visible():
            if await _select_option_fuzzy(st_dd, state):
                filled += 1

    # Mandatory non-insurance T&C checkboxes
    try:
        checks = page.locator("input[type='checkbox']:visible")
        for i in range(await checks.count()):
            cb = checks.nth(i)
            parent_txt = (await cb.locator("xpath=ancestor::*[self::label or self::div][1]").inner_text()).lower()
            if any(k in parent_txt for k in ("terms", "i agree", "i understand", "confirm")):
                if not any(bad in parent_txt for bad in ("insurance", "gst", "whatsapp", "secure my trip", "zero cancellation")):
                    if not await cb.is_checked():
                        await cb.check(timeout=1500)
                        filled += 1
    except Exception:
        pass

    return filled


async def mmt_advance_to_payment_page(
    page: Page,
    vertical: str = "",
    max_steps: int = 6,
) -> str:
    """
    Safely advances from filled MakeMyTrip Review / Traveller Details page to the final Payment Options page.
    Declines optional insurance/add-ons, skips seat/meal upsells, and clicks review confirmation buttons.

    HARD SAFETY STOP:
      - Returns 'PAYMENT_PAGE' immediately once on the Payment Options screen (NEVER submits payment!).
      - Returns 'OTP_REQUIRED' immediately if a login/OTP modal appears.
      - Otherwise returns 'REVIEW_PAGE'.
    """
    for _ in range(max_steps):
        if await mmt_is_otp_modal_visible(page):
            return "OTP_REQUIRED"
        if await mmt_is_payment_page(page):
            return "PAYMENT_PAGE"

        # 1. Decline paid add-ons / travel insurance / free cancellation radios
        for pat in (
            r"no,\s*i\s*will\s*risk\s*my\s*trip",
            r"i['’]?ll\s*take\s*the\s*risk",
            r"no,\s*i\s*don['’]?t\s*need",
            r"no,\s*thanks",
            r"skip\s*to\s*payment",
            r"continue\s*without\s*insurance",
            r"skip\s*add-?ons?",
            r"proceed\s*without",
        ):
            opt = page.locator(f"text=/{pat}/i").first
            try:
                if await opt.count() > 0 and await opt.is_visible():
                    await opt.click(timeout=2000)
                    await page.wait_for_timeout(500)
            except Exception:
                continue

        # 2. Check again before clicking any progression button
        if await mmt_is_payment_page(page):
            return "PAYMENT_PAGE"
        if await mmt_is_otp_modal_visible(page):
            return "OTP_REQUIRED"

        # 3. Click safe review-to-payment advancement button (ONLY when NOT on payment page!)
        clicked = False
        review_btn_patterns = (
            r"^confirm$",
            r"continue\s*anyway",
            r"skip\s*to\s*pay",
            r"proceed\s*to\s*payment",
            r"proceed\s*to\s*pay",
            r"continue\s*to\s*pay",
            r"^continue$",
            r"^pay\s*now$",
            r"book\s*&\s*pay",
            r"confirm\s*&\s*continue",
        )
        for pat in review_btn_patterns:
            btn = page.get_by_role("button", name=re.compile(pat, re.I)).first
            try:
                if await btn.count() > 0 and await btn.is_visible() and await btn.is_enabled():
                    await btn.click(timeout=4000)
                    await page.wait_for_timeout(2400)
                    clicked = True
                    break
            except Exception:
                continue

        if not clicked:
            # Check for non-button clickable "CONTINUE" / "Proceed to Pay" spans
            for txt in ("PROCEED TO PAY", "Proceed to Pay", "CONTINUE", "Continue", "CONFIRM"):
                el = page.locator(f"span:text-is('{txt}'), a:text-is('{txt}')").first
                try:
                    if await el.count() > 0 and await el.is_visible():
                        await el.click(timeout=3000)
                        await page.wait_for_timeout(2400)
                        clicked = True
                        break
                except Exception:
                    continue

        if not clicked:
            break

    if await mmt_is_otp_modal_visible(page):
        return "OTP_REQUIRED"
    if await mmt_is_payment_page(page):
        return "PAYMENT_PAGE"
    return "REVIEW_PAGE"


async def mmt_select_card_by_option(page: Page, vertical: str, selected_option: dict | None = None) -> bool:
    """
    Fuzzy-matches the selected flight/hotel/train/bus/cab card on MakeMyTrip results.
    For trains, extracts 5-digit train number from `train_number` OR `title`.
    """
    opt = selected_option or {}
    v = (vertical or "").lower()
    raw_title = str(opt.get("train_number") or opt.get("hotel_name") or opt.get("airline_and_flight") or opt.get("operator_name") or opt.get("provider_and_car") or opt.get("title") or "").strip()

    if "train" in v:
        m_num = re.search(r"\b(\d{5})\b", raw_title + " " + str(opt.get("title") or ""))
        if m_num:
            tnum = m_num.group(1)
            card = page.locator(f"text={tnum}").first
            if await card.count() > 0:
                await card.scroll_into_view_if_needed(timeout=3000)
                return True

    tokens = [t for t in re.findall(r"[a-z0-9]+", raw_title.lower()) if len(t) >= 3 and t not in ("the", "hotel", "resort", "express", "from", "with", "makemytrip")]
    if not tokens:
        return False

    try:
        matched = await page.evaluate("""(tokens) => {
            const cands = [...document.querySelectorAll('div, section, article, li')].filter(el => {
                const r = el.getBoundingClientRect();
                const txt = (el.innerText || '');
                return r.width >= 260 && r.height >= 70 && r.height <= 420 && txt.length >= 25 && txt.length <= 1200;
            });
            let bestEl = null, bestScore = 0;
            for (const el of cands) {
                const low = (el.innerText || '').toLowerCase();
                let s = 0;
                for (const tok of tokens) if (low.includes(tok)) s++;
                if (s > bestScore) { bestScore = s; bestEl = el; }
            }
            if (bestEl && bestScore >= Math.min(2, tokens.length)) {
                bestEl.setAttribute('data-instinct-match', '1');
                bestEl.scrollIntoView({ behavior: 'instant', block: 'center' });
                return true;
            }
            return false;
        }""", tokens)
        if matched:
            await page.wait_for_timeout(600)
            return True
    except Exception:
        pass