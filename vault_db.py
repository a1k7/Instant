import os
import re
import time
import hmac
import hashlib
import json
import secrets
import sqlite3
from cryptography.fernet import Fernet
from dotenv import load_dotenv

load_dotenv()

DB_PATH = os.getenv("VAULT_DB_PATH", "vault.db")
KEY_FILE_PATH = os.getenv("VAULT_KEY_FILE", ".vault_key")
MAX_INVITES_PER_USER = 8

_BAD_DECRYPT_SENTINEL = "Saved (re-enter to update)"

_EMAIL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.in", "yahoo.co.in",
    "outlook.com", "hotmail.com", "live.com", "icloud.com", "me.com",
    "proton.me", "protonmail.com", "rediffmail.com", "aol.com", "zoho.com",
    "gmx.com", "mail.com",
}

SERVICE_ALIASES = {
    "blinkit": ("blinkit", "grofers"),
    "zepto": ("zepto", "zeptonow"),
    "instamart": ("instamart", "swiggy_instamart", "swiggy"),
    "swiggy": ("swiggy", "instamart", "swiggy_instamart"),
    "bigbasket": ("bigbasket", "big_basket", "bb"),
    "makemytrip": ("makemytrip", "mmt"),
}


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def _get_cipher() -> Fernet:
    key = os.getenv("VAULT_ENCRYPTION_KEY", "").strip()
    if not key:
        if os.path.exists(KEY_FILE_PATH):
            with open(KEY_FILE_PATH, "r", encoding="utf-8") as f:
                key = f.read().strip()
        else:
            key = Fernet.generate_key().decode()
            with open(KEY_FILE_PATH, "w", encoding="utf-8") as f:
                f.write(key)
        os.environ["VAULT_ENCRYPTION_KEY"] = key
    return Fernet(key.encode())


def _enc(val: str) -> str:
    if not val:
        return ""
    return _get_cipher().encrypt(val.encode()).decode()


def _safe_decrypt(value: str, fernet: Fernet | None = None) -> str:
    if not value:
        return ""
    val = str(value).strip()
    if not val.startswith("gAAAAA"):
        return val
    cipher = fernet or _get_cipher()
    try:
        return cipher.decrypt(val.encode()).decode()
    except Exception:
        return _BAD_DECRYPT_SENTINEL


def _dec(val: str) -> str:
    return _safe_decrypt(val)


def validate_upi_id(vpa: str) -> bool:
    """Returns True for plausible UPI VPAs (e.g. name@okicici) and False for email addresses."""
    s = (vpa or "").strip().lower()
    if not s or " " in s or s.count("@") != 1:
        return False
    handle, psp = s.split("@", 1)
    if not re.fullmatch(r"[a-z0-9._-]{2,256}", handle):
        return False
    if not re.fullmatch(r"[a-z0-9.-]{2,64}", psp):
        return False
    if psp in _EMAIL_DOMAINS or psp.endswith((".com", ".in", ".co.in", ".org", ".net", ".io")):
        # Note: standard Indian UPI PSP handles do not contain TLDs like .com/.in
        return False
    return True


def _ensure_column(cur, table: str, column: str, col_def: str):
    existing_cols = {row[1] for row in cur.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing_cols:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")


def init_db():
    conn = _connect()
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except Exception:
        pass
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS vault_entries (
            user_id INTEGER,
            service TEXT,
            identifier TEXT,
            secret TEXT,
            address TEXT,
            upi_id TEXT,
            upi_pref TEXT DEFAULT '',
            extra_json TEXT DEFAULT '',
            PRIMARY KEY (user_id, service)
        )
    """)
    _ensure_column(cur, "vault_entries", "upi_pref", "TEXT DEFAULT ''")
    _ensure_column(cur, "vault_entries", "extra_json", "TEXT DEFAULT ''")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS price_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            vertical TEXT NOT NULL,
            origin TEXT,
            destination TEXT NOT NULL,
            travel_date TEXT,
            target_price_inr REAL NOT NULL,
            last_seen_price_inr REAL,
            active INTEGER DEFAULT 1,
            created_at INTEGER NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS travel_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            trip_id TEXT,
            doc_type TEXT NOT NULL,
            status TEXT DEFAULT 'PENDING',
            expiry_date TEXT,
            notes TEXT,
            updated_at INTEGER NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS workspace_sync_state (
            user_id INTEGER PRIMARY KEY,
            gmail_last_sync INTEGER DEFAULT 0,
            calendar_last_sync INTEGER DEFAULT 0,
            drive_last_sync INTEGER DEFAULT 0,
            access_token_enc TEXT,
            updated_at INTEGER NOT NULL
        )
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS invite_links (
            code TEXT PRIMARY KEY,
            inviter_id INTEGER NOT NULL,
            invited_user_id INTEGER,
            created_at INTEGER NOT NULL,
            used_at INTEGER
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_invite_inviter ON invite_links(inviter_id)")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS user_chat_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            role TEXT NOT NULL,
            text TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_chat_user ON user_chat_history(user_id, id)")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS trip_proposals (
            trip_id TEXT PRIMARY KEY,
            user_id INTEGER,
            proposal_json TEXT,
            selected_ids_json TEXT,
            finalized INTEGER DEFAULT 0,
            created_at INTEGER
        )
    """)
    _ensure_column(cur, "trip_proposals", "selected_ids_json", "TEXT")
    _ensure_column(cur, "trip_proposals", "finalized", "INTEGER DEFAULT 0")
    _ensure_column(cur, "trip_proposals", "created_at", "INTEGER DEFAULT 0")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS split_followups (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER,
            friend_name TEXT,
            amount REAL,
            upi_id TEXT,
            note TEXT,
            paid INTEGER DEFAULT 0
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS selected_trains (
            user_id INTEGER PRIMARY KEY,
            train_json TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS active_browser_sessions (
            user_id INTEGER PRIMARY KEY,
            cdp_url TEXT,
            updated_at INTEGER
        )
    """)
    conn.commit()
    conn.close()


def _hmac_secret() -> bytes:
    return os.getenv("HMAC_SIGNING_SECRET", "change_this_secret").encode()


def sign_state_token(user_id: int, ttl_seconds: int = 1800) -> tuple[int, str]:
    """Generates (exp, sig) HMAC token used by Vault & Google OAuth state."""
    expires = int(time.time()) + int(ttl_seconds)
    sig = hmac.new(_hmac_secret(), f"{int(user_id)}:{expires}".encode(), hashlib.sha256).hexdigest()
    return expires, sig


def verify_state_token(user_id: int, exp: int, sig: str) -> bool:
    return verify_vault_token(user_id, exp, sig)


def save_browser_cdp(user_id: int, cdp_url: str):
    init_db()
    conn = _connect()
    conn.execute(
        "REPLACE INTO active_browser_sessions (user_id, cdp_url, updated_at) VALUES (?, ?, ?)",
        (int(user_id), cdp_url, int(time.time())),
    )
    conn.commit()
    conn.close()


def get_browser_cdp(user_id: int) -> str:
    init_db()
    conn = _connect()
    row = conn.execute(
        "SELECT cdp_url FROM active_browser_sessions WHERE user_id = ?",
        (int(user_id),),
    ).fetchone()
    conn.close()
    return row[0] if row else ""


def generate_vault_link(user_id: int) -> str:
    expires, sig = sign_state_token(user_id, ttl_seconds=1800)
    base = os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/")
    return f"{base}/vault?uid={user_id}&exp={expires}&sig={sig}"


def verify_vault_token(user_id: int, exp: int, sig: str) -> bool:
    try:
        if int(time.time()) > int(exp):
            return False
        expected = hmac.new(_hmac_secret(), f"{int(user_id)}:{int(exp)}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sig or "")
    except Exception:
        return False


def save_vault_entry(
    user_id: int,
    service: str = "",
    identifier: str = "",
    secret: str = "",
    address: str = "",
    upi_id: str = "",
    app_name: str = "",
    secret_or_pass: str = "",
    upi_pref: str = "",
    extra: dict | None = None,
):
    """
    Compatible with vault_server.py and google_workspace.py calling conventions.
    Supports extra dict (e.g. access_token, refresh_token) stored encrypted in extra_json.
    """
    init_db()
    svc = (service or app_name).strip().lower().replace(" ", "_")
    if not svc:
        return
    sec_in = secret if secret else secret_or_pass

    cipher = _get_cipher()
    conn = _connect()
    existing = conn.execute(
        "SELECT identifier, secret, address, upi_id, upi_pref, extra_json FROM vault_entries WHERE user_id = ? AND service = ?",
        (int(user_id), svc),
    ).fetchone()

    old_id = _safe_decrypt(existing[0], cipher) if existing else ""
    old_sec = _safe_decrypt(existing[1], cipher) if existing else ""
    old_addr = _safe_decrypt(existing[2], cipher) if existing else ""
    old_upi = _safe_decrypt(existing[3], cipher) if existing else ""
    old_pref = existing[4] if existing and len(existing) > 4 else ""
    old_extra_raw = _safe_decrypt(existing[5], cipher) if existing and len(existing) > 5 else ""

    if old_id == _BAD_DECRYPT_SENTINEL:
        old_id = ""
    if old_sec == _BAD_DECRYPT_SENTINEL:
        old_sec = ""
    if old_addr == _BAD_DECRYPT_SENTINEL:
        old_addr = ""
    if old_upi == _BAD_DECRYPT_SENTINEL:
        old_upi = ""

    final_id = identifier.strip() if (identifier or "").strip() else old_id
    final_sec = sec_in.strip() if (sec_in or "").strip() else old_sec
    final_addr = address.strip() if (address or "").strip() else old_addr
    final_upi = upi_id.strip() if (upi_id or "").strip() else old_upi
    final_pref = upi_pref.strip() if (upi_pref or "").strip() else (old_pref or "")

    merged_extra = {}
    if old_extra_raw and old_extra_raw.startswith("{"):
        try:
            merged_extra = json.loads(old_extra_raw)
        except Exception:
            merged_extra = {}
    if extra and isinstance(extra, dict):
        merged_extra.update(extra)
    final_extra_enc = _enc(json.dumps(merged_extra)) if merged_extra else ""

    conn.execute(
        """REPLACE INTO vault_entries (user_id, service, identifier, secret, address, upi_id, upi_pref, extra_json)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            int(user_id),
            svc,
            _enc(final_id),
            _enc(final_sec),
            _enc(final_addr),
            _enc(final_upi),
            final_pref,
            final_extra_enc,
        ),
    )
    conn.commit()
    conn.close()


def get_vault_entries(user_id: int, mask: bool = True) -> dict:
    init_db()
    cipher = _get_cipher()
    conn = _connect()
    rows = conn.execute(
        "SELECT service, identifier, secret, address, upi_id, upi_pref, extra_json FROM vault_entries WHERE user_id = ?",
        (int(user_id),),
    ).fetchall()
    conn.close()
    out = {}
    for svc, ident, sec, addr, upi, pref, extra_enc in rows:
        d_id = _safe_decrypt(ident, cipher)
        d_sec = _safe_decrypt(sec, cipher)
        d_addr = _safe_decrypt(addr, cipher)
        d_upi = _safe_decrypt(upi, cipher)
        d_extra = {}
        if extra_enc:
            raw_ex = _safe_decrypt(extra_enc, cipher)
            if raw_ex.startswith("{"):
                try:
                    d_extra = json.loads(raw_ex)
                except Exception:
                    d_extra = {}

        if mask and d_sec and d_sec != _BAD_DECRYPT_SENTINEL:
            d_sec = "••••••"

        entry = {
            "identifier": d_id,
            "secret": d_sec,
            "address": d_addr,
            "upi_id": d_upi,
            "upi_pref": pref or "",
        }
        if not mask and d_extra:
            entry.update(d_extra)
        out[svc] = entry
    return out


def get_service_entry(user_id: int, service: str, mask: bool = False) -> dict:
    """Alias-aware vault entry lookup (e.g., 'instamart' <-> 'swiggy', 'mmt' <-> 'makemytrip')."""
    entries = get_vault_entries(user_id, mask=mask)
    key = (service or "").strip().lower().replace(" ", "_")
    candidates = SERVICE_ALIASES.get(key, (key,))
    for c in candidates:
        if c in entries:
            return dict(entries[c])
    # Fallback: inherit generic delivery address from another grocery service if missing
    if key in ("blinkit", "zepto", "instamart", "swiggy", "bigbasket"):
        for k in ("blinkit", "zepto", "instamart", "swiggy", "bigbasket"):
            if k in entries and entries[k].get("address"):
                return {
                    "identifier": entries[k].get("identifier", ""),
                    "secret": "",
                    "address": entries[k].get("address", ""),
                    "upi_id": entries[k].get("upi_id", ""),
                    "upi_pref": entries[k].get("upi_pref", ""),
                }
    return {}


def get_user_upi_id(user_id: int) -> str:
    """
    Returns the user's real UPI VPA ONLY.
    Never returns traveler_profile / gmail / google_oauth email addresses stored in the upi_id column!
    """
    entries = get_vault_entries(user_id, mask=False)
    upi_entry = entries.get("upi") or {}
    primary = (upi_entry.get("upi_id") or upi_entry.get("identifier") or "").strip().lower()
    if primary == _BAD_DECRYPT_SENTINEL.lower():
        primary = ""
    if validate_upi_id(primary):
        return primary

    excluded = {"traveler_profile", "gmail", "google_oauth", "upi"}
    for svc, data in entries.items():
        if svc in excluded:
            continue
        cand = (data.get("upi_id") or "").strip().lower()
        if cand != _BAD_DECRYPT_SENTINEL.lower() and validate_upi_id(cand):
            return cand
    return ""


def get_traveler_profile(user_id: int) -> dict:
    entries = get_vault_entries(user_id, mask=False)
    tp = entries.get("traveler_profile") or {}
    gmail = entries.get("gmail") or {}

    full_name = tp.get("identifier", "").strip()
    phone = tp.get("secret", "").strip()
    email = (tp.get("upi_id") or gmail.get("identifier") or "").strip()
    raw_meta = tp.get("address", "").strip()

    for bad in (_BAD_DECRYPT_SENTINEL,):
        if full_name == bad:
            full_name = ""
        if phone == bad:
            phone = ""
        if email == bad:
            email = ""
        if raw_meta == bad:
            raw_meta = ""

    age = "28"
    gender = "Male"
    billing_state = ""

    if raw_meta:
        parts = [p.strip() for p in re.split(r"[|,]", raw_meta) if p.strip()]
        for p in parts:
            if p.isdigit() and 1 <= int(p) <= 110:
                age = p
            elif p.lower() in ("male", "female", "other", "m", "f"):
                gender = "Female" if p.lower().startswith("f") else ("Male" if p.lower().startswith("m") else "Other")
            elif not full_name and not re.search(r"\d", p):
                full_name = p
            elif re.search(r"^(madhya pradesh|maharashtra|delhi|karnataka|tamil nadu|gujarat|rajasthan|uttar pradesh|west bengal|telangana|kerala|punjab|haryana|bihar|odisha|assam|goa|himachal pradesh|uttarakhand|jharkhand|chhattisgarh)$", p.strip().lower()):
                billing_state = p.strip().title()
        # Handle space-separated "24 Male"
        m_age_gen = re.search(r"\b(\d{1,3})\s+(male|female|other|m|f)\b", raw_meta, flags=re.I)
        if m_age_gen:
            if 1 <= int(m_age_gen.group(1)) <= 110:
                age = m_age_gen.group(1)
            g = m_age_gen.group(2).lower()
            gender = "Female" if g.startswith("f") else ("Male" if g.startswith("m") else "Other")

    name_parts = full_name.split() if full_name else []
    first_name = name_parts[0] if name_parts else ""
    last_name = " ".join(name_parts[1:]) if len(name_parts) > 1 else (first_name or "")

    return {
        "has_profile": bool(full_name and (phone or email)),
        "full_name": full_name,
        "first_name": first_name,
        "last_name": last_name,
        "phone": phone,
        "email": email,
        "age": age,
        "gender": gender,
        "state": billing_state,
        "address": raw_meta if ("|" not in raw_meta) else "",
        "upi_id": get_user_upi_id(user_id),
    }


def save_trip_proposal(user_id: int, trip_id: str, proposal: dict):
    init_db()
    conn = _connect()
    conn.execute(
        "REPLACE INTO trip_proposals (trip_id, user_id, proposal_json, selected_ids_json, finalized, created_at) VALUES (?, ?, ?, ?, 0, ?)",
        (trip_id, int(user_id), json.dumps(proposal), json.dumps([]), int(time.time())),
    )
    conn.commit()
    conn.close()


def get_trip_proposal(trip_id: str) -> dict | None:
    init_db()
    conn = _connect()
    row = conn.execute(
        "SELECT user_id, proposal_json, selected_ids_json, finalized FROM trip_proposals WHERE trip_id = ?",
        (trip_id,),
    ).fetchone()
    conn.close()
    if not row:
        return None
    return {
        "user_id": row[0],
        "proposal": json.loads(row[1]),
        "selected_ids": json.loads(row[2] or "[]"),
        "finalized": bool(row[3]),
    }


def update_trip_selections(trip_id: str, selected_ids: list[str]):
    init_db()
    conn = _connect()
    conn.execute(
        "UPDATE trip_proposals SET selected_ids_json = ? WHERE trip_id = ?",
        (json.dumps(selected_ids), trip_id),
    )
    conn.commit()
    conn.close()


def mark_trip_finalized(trip_id: str):
    init_db()
    conn = _connect()
    conn.execute("UPDATE trip_proposals SET finalized = 1 WHERE trip_id = ?", (trip_id,))
    conn.commit()
    conn.close()


def add_split_followup(user_id: int, friend_name: str, amount: float, upi_id: str, note: str):
    init_db()
    conn = _connect()
    conn.execute(
        "INSERT INTO split_followups (user_id, friend_name, amount, upi_id, note, paid) VALUES (?, ?, ?, ?, ?, 0)",
        (int(user_id), friend_name, float(amount), upi_id, note),
    )
    conn.commit()
    conn.close()


def get_pending_followups(user_id: int) -> list[dict]:
    init_db()
    conn = _connect()
    rows = conn.execute(
        "SELECT id, friend_name, amount, upi_id, note FROM split_followups WHERE user_id = ? AND paid = 0",
        (int(user_id),),
    ).fetchall()
    conn.close()
    return [
        {"id": r[0], "friend_name": r[1], "amount": r[2], "upi_id": r[3], "note": r[4]}
        for r in rows
    ]


def save_selected_train(user_id: int, train_obj: dict):
    init_db()
    conn = _connect()
    conn.execute(
        "REPLACE INTO selected_trains (user_id, train_json) VALUES (?, ?)",
        (int(user_id), json.dumps(train_obj)),
    )
    conn.commit()
    conn.close()


def get_selected_train(user_id: int) -> dict | None:
    init_db()
    conn = _connect()
    row = conn.execute(
        "SELECT train_json FROM selected_trains WHERE user_id = ?",
        (int(user_id),),
    ).fetchone()
    conn.close()
    if not row:
        return None
    try:
        return json.loads(row[0])
    except Exception:
        return None


def wipe_user_data(user_id: int):
    init_db()
    conn = _connect()
    for tbl in (
        "vault_entries",
        "trip_proposals",
        "split_followups",
        "selected_trains",
        "active_browser_sessions",
        "user_chat_history",
        "price_alerts",
        "travel_documents",
        "workspace_sync_state",
    ):
        conn.execute(f"DELETE FROM {tbl} WHERE user_id = ?", (int(user_id),))
    conn.commit()
    conn.close()


def save_chat_message(user_id: int, role: str, text: str):
    if not text:
        return
    init_db()
    conn = _connect()
    conn.execute(
        "INSERT INTO user_chat_history (user_id, role, text, created_at) VALUES (?, ?, ?, ?)",
        (int(user_id), role, str(text), int(time.time())),
    )
    conn.commit()
    conn.close()


def get_chat_history(user_id: int, limit: int = 20) -> list[dict]:
    init_db()
    conn = _connect()
    rows = conn.execute(
        "SELECT role, text, created_at FROM user_chat_history WHERE user_id = ? ORDER BY id DESC LIMIT ?",
        (int(user_id), int(limit)),
    ).fetchall()
    conn.close()
    rows.reverse()
    return [{"role": r[0], "text": r[1], "created_at": r[2]} for r in rows]


def wipe_user_chat_history(user_id: int):
    init_db()
    conn = _connect()
    conn.execute("DELETE FROM user_chat_history WHERE user_id = ?", (int(user_id),))
    conn.commit()
    conn.close()


def create_invite_code(inviter_id: int) -> tuple[str | None, int, str]:
    init_db()
    conn = _connect()
    row = conn.execute(
        "SELECT COUNT(*) FROM invite_links WHERE inviter_id = ?",
        (int(inviter_id),),
    ).fetchone()
    total_created = row[0] if row else 0

    if total_created >= MAX_INVITES_PER_USER:
        conn.close()
        return None, total_created, f"You've already created all {MAX_INVITES_PER_USER} of your invite links."

    code = f"inv_{secrets.token_urlsafe(6).replace('-', '').replace('_', '')[:8]}"
    conn.execute(
        "INSERT INTO invite_links (code, inviter_id, invited_user_id, created_at, used_at) VALUES (?, ?, NULL, ?, NULL)",
        (code, int(inviter_id), int(time.time())),
    )
    conn.commit()
    conn.close()
    return code, total_created + 1, "OK"


def get_user_invites(inviter_id: int) -> list[dict]:
    init_db()
    conn = _connect()
    rows = conn.execute(
        "SELECT code, invited_user_id, created_at, used_at FROM invite_links WHERE inviter_id = ? ORDER BY created_at DESC",
        (int(inviter_id),),
    ).fetchall()
    conn.close()
    return [
        {
            "code": r[0],
            "invited_user_id": r[1],
            "created_at": r[2],
            "used_at": r[3],
        }
        for r in rows
    ]


def claim_invite_code(code: str, new_user_id: int) -> tuple[bool, str, int | None]:
    init_db()
    conn = _connect()
    row = conn.execute(
        "SELECT inviter_id, invited_user_id FROM invite_links WHERE code = ?",
        (code.strip(),),
    ).fetchone()

    if not row:
        conn.close()
        return False, "This invite link is invalid or expired.", None

    inviter_id, already_used_by = row
    if int(inviter_id) == int(new_user_id):
        conn.close()
        return False, "You can't use your own invite link!", inviter_id

    if already_used_by is not None:
        conn.close()
        return False, "This invite link has already been used.", inviter_id

    conn.execute(
        "UPDATE invite_links SET invited_user_id = ?, used_at = ? WHERE code = ?",
        (int(new_user_id), int(time.time()), code.strip()),
    )
    conn.commit()
    conn.close()
    return True, "Invite redeemed! Welcome aboard.", inviter_id


def add_price_alert(user_id: int, vertical: str, origin: str, destination: str, travel_date: str, target_price: float, last_seen: float = 0.0) -> int:
    init_db()
    conn = _connect()
    cur = conn.execute(
        """INSERT INTO price_alerts (user_id, vertical, origin, destination, travel_date, target_price_inr, last_seen_price_inr, active, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)""",
        (int(user_id), vertical.lower(), origin, destination, travel_date, float(target_price), float(last_seen), int(time.time())),
    )
    conn.commit()
    alert_id = cur.lastrowid
    conn.close()
    return alert_id


def get_active_price_alerts(user_id: int | None = None) -> list[dict]:
    init_db()
    conn = _connect()
    if user_id is not None:
        rows = conn.execute(
            "SELECT id, user_id, vertical, origin, destination, travel_date, target_price_inr, last_seen_price_inr FROM price_alerts WHERE user_id = ? AND active = 1",
            (int(user_id),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, user_id, vertical, origin, destination, travel_date, target_price_inr, last_seen_price_inr FROM price_alerts WHERE active = 1"
        ).fetchall()
    conn.close()
    return [
        {
            "id": r[0], "user_id": r[1], "vertical": r[2], "origin": r[3],
            "destination": r[4], "travel_date": r[5], "target_price_inr": r[6], "last_seen_price_inr": r[7],
        }
        for r in rows
    ]


def update_price_alert_seen(alert_id: int, last_seen_price_inr: float):
    init_db()
    conn = _connect()
    conn.execute(
        "UPDATE price_alerts SET last_seen_price_inr = ? WHERE id = ?",
        (float(last_seen_price_inr), int(alert_id)),
    )
    conn.commit()
    conn.close()


def deactivate_price_alert(user_id: int, alert_id: int) -> bool:
    init_db()
    conn = _connect()
    cur = conn.execute(
        "UPDATE price_alerts SET active = 0 WHERE id = ? AND user_id = ?",
        (int(alert_id), int(user_id)),
    )
    conn.commit()
    conn.close()
    return cur.rowcount > 0


def upsert_travel_document(user_id: int, doc_type: str, status: str = "PENDING", trip_id: str = "", expiry_date: str = "", notes: str = ""):
    init_db()
    conn = _connect()
    conn.execute(
        """INSERT INTO travel_documents (user_id, trip_id, doc_type, status, expiry_date, notes, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (int(user_id), trip_id, doc_type, status, expiry_date, notes, int(time.time())),
    )
    conn.commit()
    conn.close()


def get_travel_documents(user_id: int, trip_id: str = "") -> list[dict]:
    init_db()
    conn = _connect()
    if trip_id:
        rows = conn.execute(
            "SELECT id, doc_type, status, expiry_date, notes FROM travel_documents WHERE user_id = ? AND trip_id = ?",
            (int(user_id), trip_id),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, doc_type, status, expiry_date, notes FROM travel_documents WHERE user_id = ?",
            (int(user_id),),
        ).fetchall()
    conn.close()
    return [{"id": r[0], "doc_type": r[1], "status": r[2], "expiry_date": r[3], "notes": r[4]} for r in rows]