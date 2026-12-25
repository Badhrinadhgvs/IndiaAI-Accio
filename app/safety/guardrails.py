from __future__ import annotations

import re

# Guardrail against promising refunds, discounts, cashback, vouchers, or free delivery.
# Note: negative statements like "we cannot offer discounts or refunds" are explicitly allowed.
_ALLOWED_NEGATION_RE = re.compile(
    r"(?:cannot|can'?t|not able to|unable to|do not|don'?t|no\s+discount|no\s+refund|nahi\s+de\s+sakte|"
    r"नहीं\s+दे\s+सकते|नहीं\s+कर\s+सकते|முடியாது|இல்லை)",
    re.I,
)

_FORBIDDEN_PROMISE_PATTERNS = [
    re.compile(r"\b(?:we'?ll|will|i'?ll)\s+(?:give|giving|offer|offering|issue|apply|send|provide|grant|refund)\s+(?:you\s+)?(?:a\s+)?(?:\d+%\s+)?(?:discount|refund|cashback|voucher|coupon|free\s+delivery)\b", re.I),
    re.compile(r"\b(?:guaranteed?|approved?|giving|offering|applied)\s+(?:you\s+)?(?:a\s+)?(?:\d+%\s+)?(?:discount|refund|cashback|voucher|coupon|free\s+delivery)\b", re.I),
    re.compile(r"\b\d+%\s*off\b", re.I),
    re.compile(r"\bfree\s+delivery\s+(?:for\s+you|guaranteed|approved|applied)\b", re.I),
    re.compile(r"\brefund\s+(?:will\s+be|has\s+been)\s+(?:issued|processed|sent)\b", re.I),
    re.compile(r"(?:छूट|रिफंड)\s+(?:दे\s+देंगे|मिल\s+जाएगा|दिया\s+जाएगा)"),
    re.compile(r"(?:தள்ளுபடி|பணம்\s+திரும்ப)\s+(?:வழங்கப்படும்|கிடைக்கும்)"),
]


def has_forbidden_promise(text: str) -> bool:
    if not text:
        return False
    # Check sentence-by-sentence so a refusal sentence isn't flagged as a promise.
    for sentence in re.split(r"[.!?\n।]+", text):
        s = sentence.strip()
        if not s:
            continue
        if _ALLOWED_NEGATION_RE.search(s):
            continue
        for pat in _FORBIDDEN_PROMISE_PATTERNS:
            if pat.search(s):
                return True
    return False


def assert_no_forbidden_promises(text: str) -> str:
    if has_forbidden_promise(text):
        raise ValueError("Outbound message violated no-promise safety guardrail")
    return text
