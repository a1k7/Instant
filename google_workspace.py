import os
import base64
from email.message import EmailMessage
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
import httpx
from dotenv import load_dotenv
import vault_db

load_dotenv()

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/calendar.events",
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/userinfo.email",
]


def is_google_oauth_configured() -> bool:
    return bool(os.getenv("GOOGLE_CLIENT_ID") and os.getenv("GOOGLE_CLIENT_SECRET"))


def get_redirect_uri() -> str:
    base = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return f"{base}/oauth/google/callback"


def build_google_oauth_url(user_id: int, login_hint: str = "") -> str:
    exp, sig = vault_db.sign_state_token(user_id, ttl_seconds=1800)
    state = f"{user_id}:{exp}:{sig}"
    params = {
        "client_id": os.getenv("GOOGLE_CLIENT_ID", ""),
        "redirect_uri": get_redirect_uri(),
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "select_account consent",
        "state": state,
    }
    if login_hint.strip():
        params["login_hint"] = login_hint.strip()
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


async def exchange_code_for_tokens(code: str) -> dict:
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": os.getenv("GOOGLE_CLIENT_ID", ""),
                "client_secret": os.getenv("GOOGLE_CLIENT_SECRET", ""),
                "redirect_uri": get_redirect_uri(),
                "grant_type": "authorization_code",
            },
            timeout=15.0,
        )
        resp.raise_for_status()
        tokens = resp.json()

        email_addr = "google-oauth-user"
        if tokens.get("access_token"):
            uinfo = await client.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
                timeout=10.0,
            )
            if uinfo.status_code == 200:
                email_addr = uinfo.json().get("email", email_addr)
        tokens["email"] = email_addr
        return tokens


async def _get_valid_access_token(user_id: int) -> str | None:
    vault = vault_db.get_vault_entries(user_id, mask=False)
    g = vault.get("google_oauth")
    if not g or not g.get("refresh_token"):
        return None
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": os.getenv("GOOGLE_CLIENT_ID", ""),
                "client_secret": os.getenv("GOOGLE_CLIENT_SECRET", ""),
                "refresh_token": g["refresh_token"],
                "grant_type": "refresh_token",
            },
            timeout=15.0,
        )
        if resp.status_code != 200:
            return g.get("access_token")
        new_tok = resp.json().get("access_token")
        if new_tok:
            vault_db.save_vault_entry(
                user_id=user_id,
                app_name="google_oauth",
                identifier=g.get("identifier", "Google Account"),
                secret_or_pass="",
                address="Google Cloud OAuth Connected",
                upi_id=g.get("upi_id", ""),
                upi_pref="Google Workspace API",
                extra={"access_token": new_tok, "refresh_token": g["refresh_token"]},
            )
        return new_tok


async def fetch_recent_gmail_messages(user_id: int, max_results: int = 6, query: str = "") -> list[dict]:
    token = await _get_valid_access_token(user_id)
    if not token:
        return []
    headers = {"Authorization": f"Bearer {token}"}
    messages_out = []
    params = {"maxResults": max_results}
    if query.strip():
        params["q"] = query.strip()

    async with httpx.AsyncClient() as client:
        list_resp = await client.get(
            "https://gmail.googleapis.com/gmail/v1/users/me/messages",
            headers=headers,
            params=params,
            timeout=15.0,
        )
        if list_resp.status_code != 200:
            return []
        for item in list_resp.json().get("messages", []):
            m_resp = await client.get(
                f"https://gmail.googleapis.com/gmail/v1/users/me/messages/{item['id']}"
                "?format=metadata&metadataHeaders=Subject&metadataHeaders=From&metadataHeaders=Date",
                headers=headers,
                timeout=10.0,
            )
            if m_resp.status_code == 200:
                data = m_resp.json()
                hdrs = {
                    h["name"].lower(): h["value"]
                    for h in data.get("payload", {}).get("headers", [])
                }
                messages_out.append({
                    "id": item["id"],
                    "subject": hdrs.get("subject", "(No Subject)"),
                    "from": hdrs.get("from", ""),
                    "date": hdrs.get("date", ""),
                    "snippet": data.get("snippet", ""),
                })
    return messages_out


async def extract_travel_context_from_gmail(user_id: int, max_results: int = 8) -> list[dict]:
    """Pulls recent travel bookings, PNRs, hotel vouchers, and MakeMyTrip emails from Gmail."""
    q = "subject:(booking OR itinerary OR ticket OR PNR OR confirmation OR MakeMyTrip OR IRCTC OR flight OR hotel OR train)"
    return await fetch_recent_gmail_messages(user_id, max_results=max_results, query=q)


async def fetch_upcoming_calendar_events(user_id: int, days_ahead: int = 30, max_results: int = 10) -> list[dict]:
    """Fetches upcoming events from the user's primary Google Calendar."""
    token = await _get_valid_access_token(user_id)
    if not token:
        return []
    now = datetime.now(timezone.utc)
    time_min = now.isoformat()
    time_max = (now + timedelta(days=days_ahead)).isoformat()

    headers = {"Authorization": f"Bearer {token}"}
    params = {
        "timeMin": time_min,
        "timeMax": time_max,
        "singleEvents": "true",
        "orderBy": "startTime",
        "maxResults": max_results,
    }
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            "https://www.googleapis.com/calendar/v3/calendars/primary/events",
            headers=headers,
            params=params,
            timeout=15.0,
        )
        if resp.status_code != 200:
            return []
        events_out = []
        for ev in resp.json().get("items", []):
            start = ev.get("start", {}).get("dateTime") or ev.get("start", {}).get("date", "")
            events_out.append({
                "summary": ev.get("summary", "(Untitled)"),
                "start": start,
                "location": ev.get("location", ""),
            })
        return events_out


async def get_workspace_grounding_summary(user_id: int) -> str:
    """Builds a compact text summary of Gmail travel emails + upcoming Calendar events."""
    emails = await extract_travel_context_from_gmail(user_id, max_results=5)
    events = await fetch_upcoming_calendar_events(user_id, days_ahead=30, max_results=8)

    if not emails and not events:
        return "Google Workspace is not connected or has no upcoming travel emails/events."

    lines = []
    if emails:
        lines.append("Recent Travel Emails (Gmail):")
        for e in emails:
            lines.append(f"- {e['subject']} ({e['date'][:16]}): {e['snippet'][:120]}")
    if events:
        lines.append("\nUpcoming Calendar Events:")
        for ev in events:
            loc = f" @ {ev['location']}" if ev["location"] else ""
            lines.append(f"- {ev['start'][:16]} — {ev['summary']}{loc}")
    return "\n".join(lines)


async def create_gmail_draft(user_id: int, to_addr: str, subject: str, body_text: str) -> bool:
    """Creates a real draft inside the user's Gmail Drafts folder without sending it."""
    token = await _get_valid_access_token(user_id)
    if not token:
        return False
    msg = EmailMessage()
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg.set_content(body_text)
    raw_b64 = base64.urlsafe_b64encode(msg.as_bytes()).decode()

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "https://gmail.googleapis.com/gmail/v1/users/me/drafts",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json={"message": {"raw": raw_b64}},
            timeout=15.0,
        )
        return resp.status_code in (200, 201)


async def create_google_calendar_event(
    user_id: int, title: str, start_iso: str, location: str, description: str
) -> str | None:
    """Inserts event directly into the user's primary Google Calendar and returns the HTML link."""
    token = await _get_valid_access_token(user_id)
    if not token:
        return None
    try:
        dt_start = datetime.fromisoformat(start_iso.replace("Z", ""))
    except Exception:
        dt_start = datetime.now() + timedelta(days=1)
    dt_end = dt_start + timedelta(hours=2)

    event_payload = {
        "summary": title,
        "location": location,
        "description": description,
        "start": {"dateTime": dt_start.strftime("%Y-%m-%dT%H:%M:%S+05:30"), "timeZone": "Asia/Kolkata"},
        "end": {"dateTime": dt_end.strftime("%Y-%m-%dT%H:%M:%S+05:30"), "timeZone": "Asia/Kolkata"},
    }
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "https://www.googleapis.com/calendar/v3/calendars/primary/events",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            json=event_payload,
            timeout=15.0,
        )
        if resp.status_code in (200, 201):
            return resp.json().get("htmlLink")
    return None