from __future__ import annotations

import logging
import re
from typing import Iterable

# Indian mobile numbers: optional +91/91/0 prefix, optional spaces/dashes, starting with 6-9
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?91[\s\-]?|0)?([6-9]\d{2}[\s\-]?\d{3}[\s\-]?\d{4})(?!\d)"
)
# Also catch plain 10-digit numbers even with arbitrary leading digit
_TEN_DIGIT_RE = re.compile(r"(?<!\d)\d{10}(?!\d)")
# Email addresses
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
# Bearer tokens / API keys in logs
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]{8,}", re.I)
_API_KEY_RE = re.compile(r"\b(AIza[0-9A-Za-z_\-]{20,}|sk-[0-9A-Za-z_\-]{16,})\b")
# Indian pincodes (6 digits, or 5-digit typo after pin/pincode label)
_PIN_LABELED_RE = re.compile(
    r"(\b(?:pin|pincode|pin\s*code|पिन|पिनकोड|பின்கோடு)\s*[:\-]?\s*)(\d{5,6})\b",
    re.I,
)
_PIN_SIX_RE = re.compile(r"(?<!\d)([1-9]\d{5})(?!\d)")
# Address-like segments (flat/house/plot/door/apartment/sector/lane/road/nagar/colony)
_ADDR_LINE_RE = re.compile(
    r"\b(?:flat|house|h\.?\s*no\.?|plot|door|d\.?\s*no\.?|apartment|apt|villa|block|tower|wing|floor|room|sector|lane|street|st\.?|road|rd\.?|cross|main|nagar|colony|enclave|extension|extn|b-\d+|a-\d+|c-\d+)\b[^.!?\n]{0,80}",
    re.I,
)


def scrub_log_text(text: str) -> str:
    """Scrub phones, pincodes, emails, bearer tokens, API keys, and address fragments from logs."""
    out = _BEARER_RE.sub(r"\1[REDACTED]", text)
    out = _API_KEY_RE.sub("[REDACTED_KEY]", out)
    out = _EMAIL_RE.sub("[EMAIL]", out)
    out = _PHONE_RE.sub("[PHONE]", out)
    out = _TEN_DIGIT_RE.sub("[PHONE]", out)
    out = _PIN_LABELED_RE.sub(r"\1[PIN]", out)
    out = _PIN_SIX_RE.sub("[PIN]", out)
    return out


class PIIMasker:
    """Mask known shipment PII and inline customer PII before sending text to an LLM or logs."""

    def __init__(
        self,
        *,
        customer_name: str | None = None,
        known_phones: Iterable[str] = (),
        known_addresses: Iterable[str] = (),
        known_pincodes: Iterable[str] = (),
    ) -> None:
        self.name_tokens: list[str] = []
        if customer_name:
            full = customer_name.strip()
            if full:
                self.name_tokens.append(full)
            for part in re.split(r"\s+", full):
                clean = part.strip(",.;:")
                if len(clean) >= 3 and clean.lower() not in {"the", "and", "mr.", "mrs", "ms."}:
                    self.name_tokens.append(clean)
        # Longest first so full name masks before individual tokens
        self.name_tokens.sort(key=len, reverse=True)

        self.known_phones = [
            "".join(ch for ch in str(p) if ch.isdigit())[-10:]
            for p in known_phones
            if p and len("".join(ch for ch in str(p) if ch.isdigit())) >= 7
        ]
        self.known_addresses = [a.strip() for a in known_addresses if a and len(a.strip()) >= 4]
        self.known_addresses.sort(key=len, reverse=True)
        self.known_pincodes = [str(p).strip() for p in known_pincodes if p and len(str(p).strip()) >= 5]

    def mask(self, text: str) -> str:
        if not text:
            return text
        out = text

        # 1. Known addresses
        for addr in self.known_addresses:
            out = re.sub(re.escape(addr), "[ADDRESS]", out, flags=re.I)

        # 2. Known customer name (full + parts)
        for token in self.name_tokens:
            out = re.sub(rf"(?<!\w){re.escape(token)}(?!\w)", "[NAME]", out, flags=re.I)

        # 3. Known phone digits
        for digits in self.known_phones:
            if len(digits) == 10:
                flex = r"[\s\-]?".join([digits[:3], digits[3:6], digits[6:]])
                out = re.sub(rf"(?:\+?91[\s\-]?|0)?(?:{re.escape(digits)}|{flex})", "[PHONE]", out)
            else:
                out = out.replace(digits, "[PHONE]")

        # 4. Known pincodes
        for pin in self.known_pincodes:
            out = re.sub(rf"(?<!\d){re.escape(pin)}(?!\d)", "[PIN]", out)

        # 5. Inline regex patterns (phones, emails, keys, labeled/6-digit pins, address fragments)
        out = _BEARER_RE.sub(r"\1[REDACTED]", out)
        out = _API_KEY_RE.sub("[REDACTED_KEY]", out)
        out = _EMAIL_RE.sub("[EMAIL]", out)
        out = _PHONE_RE.sub("[PHONE]", out)
        out = _TEN_DIGIT_RE.sub("[PHONE]", out)
        out = _PIN_LABELED_RE.sub(r"\1[PIN]", out)
        out = _PIN_SIX_RE.sub("[PIN]", out)
        out = _ADDR_LINE_RE.sub("[ADDRESS]", out)

        return out


class PIILogFilter(logging.Filter):
    """Logging filter that scrubs PII and secrets from every formatted log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
            scrubbed = scrub_log_text(msg)
            record.msg = scrubbed
            record.args = ()
        except Exception:
            record.msg = "[LOG_SCRUB_ERROR]"
            record.args = ()
        return True


def install_pii_log_filter() -> None:
    """Attach PIILogFilter globally and silence verbose httpx/httpcore body logs."""
    filt = PIILogFilter()
    root = logging.getLogger()
    if not any(isinstance(f, PIILogFilter) for f in root.filters):
        root.addFilter(filt)
    for handler in root.handlers:
        if not any(isinstance(f, PIILogFilter) for f in handler.filters):
            handler.addFilter(filt)
    # Prevent raw URLs/headers/bodies from hitting debug logs
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
