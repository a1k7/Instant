import re
import asyncio
from urllib.parse import urlparse

from grocery_checkout_helper import (
    grocery_ensure_logged_in,
    grocery_submit_otp,
    grocery_build_cart,
    grocery_open_upi_checkout,
)

GROCERY_APPS = {"blinkit", "zepto", "instamart", "swiggy", "bigbasket"}

SITE_HOME_URLS = {
    "blinkit": "https://blinkit.com",
    "zepto": "https://www.zeptonow.com",
    "instamart": "https://www.swiggy.com/instamart",
    "swiggy": "https://www.swiggy.com/instamart",
    "bigbasket": "https://www.bigbasket.com",
    "zomato": "https://www.zomato.com",
    "amazon": "https://www.amazon.in",
    "flipkart": "https://www.flipkart.com",
    "myntra": "https://www.myntra.com",
    "ajio": "https://www.ajio.com",
    "makemytrip": "https://www.makemytrip.com",
    "irctc": "https://www.irctc.co.in",
    "booking": "https://www.booking.com",
    "bookmyshow": "https://in.bookmyshow.com",
}

REFUND_SUPPORT_URLS = {
    "swiggy": "https://www.swiggy.com/support",
    "zomato": "https://www.zomato.com/orders",
    "amazon": "https://www.amazon.in/gp/help/customer/display.html",
}


def _site_url(app_name: str, target_url: str = "") -> str:
    if target_url and target_url.startswith("http"):
        return target_url
    key = "".join(ch for ch in (app_name or "").lower() if ch.isalnum())
    return SITE_HOME_URLS.get(key, f"https://www.{key}.com" if key else "https://www.google.com")


def _detect_grocery_app_from_url(url: str) -> str:
    host = (urlparse(url or "").netloc or "").lower()
    if "blinkit" in host:
        return "blinkit"
    if "zeptonow" in host or "zepto" in host:
        return "zepto"
    if "swiggy" in host:
        return "instamart"
    if "bigbasket" in host:
        return "bigbasket"
    return ""


async def _scrape_amount_and_upi(page, fallback_amount: float = 0.0) -> tuple[str, str, str]:
    """Extracts payable INR total and any upi://pay URI visible on non-grocery pages."""
    numeric_amt = ""
    upi_uri = ""
    try:
        info = await page.evaluate(r"""() => {
            const upiLink = document.querySelector('a[href^="upi://"]');
            const text = document.body ? (document.body.innerText || "") : "";
            return {
                upi: upiLink ? upiLink.getAttribute('href') : "",
                text: text.slice(0, 12000),
            };
        }""")
        upi_uri = (info.get("upi") or "").strip()
        body_text = info.get("text") or ""

        m_labeled = re.search(
            r"(?:grand\s*total|to\s*pay|bill\s*total|order\s*total|amount\s*payable|total\s*amount)\D{0,25}(?:₹|rs\.?|inr)\s*([0-9][0-9,]*(?:\.\d{1,2})?)",
            body_text,
            flags=re.IGNORECASE,
        )
        if m_labeled:
            numeric_amt = m_labeled.group(1).replace(",", "")
    except Exception:
        pass

    if not numeric_amt and fallback_amount and fallback_amount > 0:
        numeric_amt = f"{fallback_amount:.2f}".rstrip("0").rstrip(".")

    detected_label = f"₹{numeric_amt}" if numeric_amt else "See Checkout Total"
    return detected_label, numeric_amt, upi_uri


async def ensure_logged_in(self, app_name: str, cred: dict | None, target_url: str = "") -> str:
    """Uses deterministic grocery login for Blinkit/Zepto/Instamart/BigBasket; vision login otherwise."""
    await self.start()
    key = (app_name or "").strip().lower()
    entry_url = _site_url(app_name, target_url)

    if key in GROCERY_APPS:
        tab = await self.get_or_create_domain_tab(entry_url)
        self.page = tab
        self._last_grocery_app = key
        res = await grocery_ensure_logged_in(
            tab,
            key,
            cred or {},
            user_id=self.user_id,
            target_url=entry_url,
        )
        self._last_login_result = res
        return str(res.get("status") or "LOGGED_IN").upper()

    res = await self.verify_or_login_site(app_name, entry_url, cred or {})
    if isinstance(res, dict):
        st = str(res.get("status") or "LOGGED_IN").upper()
        if st == "CAPTCHA_REQUIRED":
            return "CAPTCHA_OR_SUBMIT_REQUIRED"
        if st in ("OTP_REQUIRED", "NEED_CREDENTIALS", "CAPTCHA_OR_SUBMIT_REQUIRED"):
            return st
        return "LOGGED_IN"
    return str(res or "LOGGED_IN")


async def submit_otp(self, otp: str, address: str = "") -> bool:
    """Uses deterministic split-box grocery OTP submitter on grocery domains; generic fallback otherwise."""
    await self.start()
    page = self.page
    if not page:
        return False

    grocery_app = getattr(self, "_last_grocery_app", "") or _detect_grocery_app_from_url(page.url)
    if grocery_app in GROCERY_APPS and _detect_grocery_app_from_url(page.url):
        res = await grocery_submit_otp(page, otp, address=address)
        self._last_otp_result = res
        return bool(res.get("ok"))

    digits = re.sub(r"\D", "", str(otp or ""))
    if not digits:
        return False

    filled = False
    try:
        multi = page.locator("input[maxlength='1']:visible")
        multi_count = await multi.count()
        if multi_count >= 4 and len(digits) >= 4:
            for i, ch in enumerate(digits[:multi_count]):
                box = multi.nth(i)
                await box.click()
                await box.fill(ch)
            filled = True
        else:
            for sel in (
                "input[autocomplete='one-time-code']",
                "input[name*='otp' i]",
                "input[id*='otp' i]",
                "input[placeholder*='otp' i]",
                "input[placeholder*='code' i]",
                "input[type='tel']",
                "input[inputmode='numeric']",
            ):
                loc = page.locator(sel)
                if await loc.count() > 0 and await loc.first.is_visible():
                    await loc.first.click()
                    await loc.first.fill(digits)
                    filled = True
                    break

        if filled:
            btn_clicked = False
            for txt in ("verify", "continue", "submit", "confirm", "next", "proceed", "login", "sign in"):
                btn = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE)).first
                try:
                    if await btn.is_visible(timeout=400):
                        await btn.click()
                        btn_clicked = True
                        break
                except Exception:
                    continue
            if not btn_clicked:
                await page.keyboard.press("Enter")
            await asyncio.sleep(2.5)
    except Exception:
        return False

    if address:
        try:
            await self._wait_for_page_ready(page)
        except Exception:
            pass
    return filled


async def build_cart(
    self,
    app_name: str,
    items: list[dict],
    address: str = "",
    append: bool = False,
    existing_added: list[str] | None = None,
) -> dict:
    """Deterministic multi-item grocery cart builder (never loops inside the vision agent)."""
    await self.start()
    key = (app_name or "blinkit").strip().lower()
    url = _site_url(key)
    tab = await self.get_or_create_domain_tab(url)
    self.page = tab
    self._last_grocery_app = key

    return await grocery_build_cart(
        page=tab,
        app_name=key,
        items=items,
        address=address,
        user_id=self.user_id,
        append=append,
        existing_added=existing_added,
    )


async def compare_blinkit_vs_zepto(self, items: list[dict], vault: dict) -> dict:
    """Builds carts deterministically on Blinkit and Zepto and picks the lower non-zero total."""
    b_res = await self.build_cart("blinkit", items, (vault.get("blinkit") or {}).get("address", ""))
    b_tab = self.page
    z_res = await self.build_cart("zepto", items, (vault.get("zepto") or {}).get("address", ""))
    z_tab = self.page

    b_tot = float(b_res.get("est_total") or 0.0)
    z_tot = float(z_res.get("est_total") or 0.0)
    if b_tot > 0 and z_tot > 0:
        winner = "blinkit" if b_tot <= z_tot else "zepto"
    elif z_tot > 0:
        winner = "zepto"
    else:
        winner = "blinkit"

    self._last_grocery_app = winner
    win_tab = b_tab if winner == "blinkit" else z_tab
    if win_tab and not win_tab.is_closed():
        await win_tab.bring_to_front()
        self.page = win_tab

    return {
        "stores": {"blinkit": b_res, "zepto": z_res},
        "winner": winner,
    }


async def open_merchant_upi_checkout(self, user_upi_id: str, fallback_amount: float = 0.0) -> dict:
    """Navigates from open cart to merchant UPI screen and stops before final Pay."""
    await self.start()
    page = self.page
    grocery_app = getattr(self, "_last_grocery_app", "") or _detect_grocery_app_from_url(page.url if page else "")

    if grocery_app in GROCERY_APPS:
        return await grocery_open_upi_checkout(
            page=page,
            app_name=grocery_app,
            user_upi_id=user_upi_id,
            fallback_amount=fallback_amount,
            user_id=self.user_id,
        )

    goal = (
        f"From the current cart/checkout page, proceed to the Payment options screen, "
        f"select UPI payment method, and if a UPI ID input field is shown enter '{user_upi_id}'. "
        f"STOP strictly BEFORE clicking final Pay/Confirm Order."
    )
    try:
        await self.run_vision_agent_on_page(
            page=page,
            url=page.url,
            goal=goal,
            max_steps=12,
            keep_other_tabs=True,
        )
    except Exception:
        pass

    await asyncio.sleep(1.5)
    shot = f"upi_checkout_{self.user_id}.png"
    try:
        await page.screenshot(path=shot, full_page=False)
    except Exception:
        shot = ""

    detected_amt, numeric_amt, upi_uri = await _scrape_amount_and_upi(page, fallback_amount=fallback_amount)
    return {
        "detected_amount": detected_amt,
        "numeric_amount": numeric_amt,
        "upi_uri": upi_uri,
        "payment_screenshot": shot,
        "screenshot": shot,
        "url": page.url,
    }


async def open_refund_support_chat(self, merchant: str) -> str:
    await self.start()
    key = (merchant or "").lower().strip()
    url = REFUND_SUPPORT_URLS.get(key, f"https://www.{key}.com/support" if key else "https://www.google.com")
    tab = await self.get_or_create_domain_tab(url)
    self.page = tab
    try:
        await tab.goto(url, wait_until="domcontentloaded", timeout=25000)
    except Exception:
        pass
    return tab.url or url


async def universal_buy_and_checkout(
    self,
    site_name: str,
    site_url: str,
    task_instruction: str,
    profile: dict | None = None,
    max_steps: int = 20,
) -> dict:
    await self.start()
    if site_url and site_url.startswith("http"):
        tab = await self.get_or_create_domain_tab(site_url)
        self.page = tab
        target_url = site_url
    else:
        tab = self.page
        target_url = tab.url if tab else _site_url(site_name)

    goal = (
        f"On {site_name}, complete this task: {task_instruction}. "
        f"Add the matching item to cart and proceed to the Checkout / Payment screen. "
        f"If login/OTP is requested, STOP immediately and report OTP required. "
        f"STOP strictly before clicking the final Pay / Place Order button."
    )
    try:
        res = await self.run_vision_agent_on_page(
            page=tab,
            url=target_url,
            goal=goal,
            max_steps=max_steps,
            keep_other_tabs=True,
            profile=profile or {},
        ) or {}
    except Exception as e:
        res = {"status": "ERROR", "note": str(e)}

    await asyncio.sleep(1.5)
    shot = f"universal_{self.user_id}.png"
    try:
        await tab.screenshot(path=shot, full_page=False)
    except Exception:
        shot = res.get("screenshot", "") if isinstance(res, dict) else ""

    status = str(res.get("status") or "READY_FOR_PAYMENT").upper() if isinstance(res, dict) else "READY_FOR_PAYMENT"
    try:
        body_low = (await tab.inner_text("body")).lower()
        if any(k in body_low for k in ("enter otp", "one time password", "enter the 6-digit code", "verification code")):
            status = "OTP_REQUIRED"
    except Exception:
        pass

    detected_amt, numeric_amt, upi_uri = await _scrape_amount_and_upi(tab, fallback_amount=0.0)
    return {
        "status": status,
        "screenshot": shot,
        "detected_amount": detected_amt,
        "numeric_amount": numeric_amt,
        "upi_uri": upi_uri,
        "url": tab.url if tab else target_url,
    }


def attach_legacy_methods(cls):
    """Attaches methods onto UserBrowserSession."""
    methods = {
        "ensure_logged_in": ensure_logged_in,
        "submit_otp": submit_otp,
        "build_cart": build_cart,
        "compare_blinkit_vs_zepto": compare_blinkit_vs_zepto,
        "open_merchant_upi_checkout": open_merchant_upi_checkout,
        "open_refund_support_chat": open_refund_support_chat,
        "universal_buy_and_checkout": universal_buy_and_checkout,
    }
    attached = []
    for name, fn in methods.items():
        if not hasattr(cls, name):
            setattr(cls, name, fn)
            attached.append(name)
    return attached