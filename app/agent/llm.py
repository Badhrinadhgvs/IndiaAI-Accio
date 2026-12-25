from __future__ import annotations

import json
import logging
import time
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from app.config import get_settings
from app.models import LLMUsage
from app.safety.pii import PIIMasker

logger = logging.getLogger(__name__)

# Conservative Gemini 2.5 Flash approximate pricing (USD per 1M tokens) -> INR
_INPUT_USD_PER_1M = 0.30
_OUTPUT_USD_PER_1M = 2.50
_USD_TO_INR = 86.0

AllowedIntent = Literal[
    "reattempt",
    "prepaid",
    "rto",
    "opt_out",
    "close_politely",
    "no_promise",
    "redirect",
    "confirm_yes",
    "confirm_no",
    "unclear",
]


class LLMClassification(BaseModel):
    intent: AllowedIntent
    day_offset: int | None = Field(default=None, ge=-30, le=30)
    slot: Literal["morning", "afternoon", "evening"] | None = None
    language: Literal["en", "hinglish", "hi", "ta"] | None = None
    confidence: float = Field(ge=0.0, le=1.0)


_SYSTEM_PROMPT = (
    "You classify a customer reply for a failed cash-on-delivery shipment. "
    "Return ONLY strict JSON matching: "
    '{"intent": one of ["reattempt","prepaid","rto","opt_out","close_politely","no_promise","redirect","confirm_yes","confirm_no","unclear"], '
    '"day_offset": integer or null (0=today,1=tomorrow,2=day after tomorrow), '
    '"slot": "morning"|"afternoon"|"evening"|null, '
    '"language": "en"|"hinglish"|"hi"|"ta"|null, '
    '"confidence": float 0..1}. '
    "Never generate reply prose. Never promise refunds or discounts. "
    "Frustration/insults like 'stop wasting my time' are close_politely, NOT opt_out."
)


def estimate_cost_inr(prompt_tokens: int, completion_tokens: int) -> float:
    usd = (prompt_tokens / 1_000_000.0) * _INPUT_USD_PER_1M + (
        completion_tokens / 1_000_000.0
    ) * _OUTPUT_USD_PER_1M
    return usd * _USD_TO_INR


async def classify_with_llm(
    text: str,
    *,
    masker: PIIMasker,
    state: str,
    reason_code: str,
    conversation_id: str | None = None,
    db=None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> LLMClassification | None:
    """Classify an unclear non-address message via Gemini using strictly PII-masked text.

    Returns None gracefully if LLM_API_KEY is missing, provider != gemini,
    network/API fails, or response JSON is invalid.
    """
    settings = get_settings()
    if settings.llm_provider.lower() != "gemini" or not settings.llm_api_key:
        return None

    masked_text = masker.mask(text)
    user_payload = json.dumps(
        {"state": state, "reason_code": reason_code, "customer_message": masked_text},
        ensure_ascii=False,
    )
    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{settings.llm_model}:generateContent"
    )
    headers = {"x-goog-api-key": settings.llm_api_key, "Content-Type": "application/json"}
    body = {
        "system_instruction": {"parts": [{"text": _SYSTEM_PROMPT}]},
        "contents": [{"role": "user", "parts": [{"text": user_payload}]}],
        "generationConfig": {
            "temperature": 0.0,
            "responseMimeType": "application/json",
            "maxOutputTokens": 120,
        },
    }

    t0 = time.monotonic()
    try:
        async with httpx.AsyncClient(timeout=6.0, transport=transport) as client:
            resp = await client.post(url, headers=headers, json=body)
        latency_ms = int((time.monotonic() - t0) * 1000)
        if resp.status_code != 200:
            logger.warning("Gemini classifier returned HTTP %s", resp.status_code)
            return None
        data = resp.json()
        candidates = data.get("candidates") or []
        parts = (((candidates[0] if candidates else {}).get("content") or {}).get("parts")) or []
        raw_json = parts[0].get("text", "") if parts else ""
        parsed = LLMClassification.model_validate_json(raw_json)

        usage = data.get("usageMetadata") or {}
        prompt_toks = int(usage.get("promptTokenCount") or 0)
        completion_toks = int(usage.get("candidatesTokenCount") or 0)
        cost_inr = estimate_cost_inr(prompt_toks, completion_toks)
        if db is not None:
            db.add(
                LLMUsage(
                    conversation_id=conversation_id,
                    provider="gemini",
                    model=settings.llm_model,
                    prompt_tokens=prompt_toks,
                    completion_tokens=completion_toks,
                    cost_inr=cost_inr,
                    latency_ms=latency_ms,
                )
            )
            db.flush()
        return parsed
    except Exception as exc:
        logger.warning("Gemini classifier unavailable: %s", type(exc).__name__)
        return None
