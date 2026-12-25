import re

# Patterns that must NEVER be clicked autonomously without explicit user approval
HIGH_RISK_CLICK_PATTERNS = re.compile(
    r"\b(pay\s*now|proceed\s*to\s*pay|pay\s*₹|pay\s*rs|place\s*order|confirm\s*booking|"
    r"complete\s*payment|buy\s*now|send\s*money|authorize\s*payment|confirm\s*&\s*pay|"
    r"submit\s*order|delete\s*account)\b",
    re.I,
)

# Domains where credential injection is explicitly permitted (add any new sites here)
SENSITIVE_TOKEN_KEYS = {
    "{{VAULT_ID}}": "identifier",
    "{{VAULT_SECRET}}": "secret",
    "{{VAULT_PHONE}}": "phone",
    "{{VAULT_EMAIL}}": "email",
    "{{VAULT_UPI}}": "upi_id",
    "{{VAULT_NAME}}": "full_name",
}


def build_secret_map(cred: dict | None = None, profile: dict | None = None) -> dict:
    """Builds a local-only dictionary mapping stand-in tokens to real decrypted values."""
    c = cred or {}
    p = profile or {}
    return {
        "{{VAULT_ID}}": str(c.get("identifier") or ""),
        "{{VAULT_SECRET}}": str(c.get("secret") or ""),
        "{{VAULT_PHONE}}": str(p.get("phone") or c.get("identifier") or ""),
        "{{VAULT_EMAIL}}": str(p.get("email") or ""),
        "{{VAULT_UPI}}": str(c.get("upi_id") or p.get("upi_id") or ""),
        "{{VAULT_NAME}}": str(p.get("full_name") or ""),
    }


def resolve_standin_tokens(text_to_type: str, secret_map: dict | None) -> str:
    """Swaps stand-in tokens with real secrets right before Playwright types them.
    Refuses to inject empty values or placeholder error strings."""
    if not text_to_type or not secret_map:
        return text_to_type
    resolved = text_to_type
    for token, real_val in secret_map.items():
        if token in resolved:
            if not real_val or "re-enter to update" in real_val.lower():
                return ""
            resolved = resolved.replace(token, real_val)
    return resolved


def is_high_risk_action(element_text: str, reason: str = "") -> bool:
    """Returns True if the target button/action could spend money or commit an irreversible write."""
    combined = f"{element_text or ''} {reason or ''}"
    return bool(HIGH_RISK_CLICK_PATTERNS.search(combined))