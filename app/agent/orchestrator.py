from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import date, datetime
from typing import Any, Callable

from sqlalchemy.orm import Session

from app.agent.dates import (
    format_date_label,
    resolve_day_offset,
    valid_delivery_dates,
)
from app.agent.language import detect_language
from app.agent.llm import classify_with_llm
from app.agent.rules import RuleResult, classify_with_rules
from app.agent.templates import render
from app.config import get_settings, hash_phone
from app.models import (
    Conversation,
    Message,
    OptedOutPhone,
    Shipment,
    TimelineEvent,
    WriteAttempt,
    json_dumps,
    utcnow,
)
from app.safety.pii import PIIMasker, scrub_log_text
from app.tms.client import TMSCallResult, TMSClient, compute_idempotency_key

logger = logging.getLogger(__name__)

# Per-conversation locks prevent concurrent turns from racing or double-writing.
_conv_locks: dict[str, asyncio.Lock] = {}
# Eval API keys live only in memory keyed by conversation_id (never persisted or logged).
_eval_api_keys: dict[str, str] = {}
# Raw phone numbers kept only in memory for PII masking during active LLM calls (never logged/sent).
_known_phones_mem: dict[str, list[str]] = {}

ALL_ACTIONS = ("reattempt", "address_update", "prepaid", "rto")
OPEN_STATES = ("new", "active", "awaiting_confirmation", "awaiting_pincode")
MAX_CUSTOMER_TEXT_LEN = 1000
_ALLOWED_SCRIPT_CHAR_RE = re.compile(r"[A-Za-z0-9\u0900-\u097F\u0B80-\u0BFF]")
_UNEXPECTED_SCRIPT_RE = re.compile(
    r"[\u0400-\u04FF\u0600-\u06FF\u0590-\u05FF\u3040-\u30FF\u4E00-\u9FFF\uAC00-\uD7AF]"
)


def get_conversation_lock(conversation_id: str) -> asyncio.Lock:
    lock = _conv_locks.get(conversation_id)
    if lock is None:
        lock = asyncio.Lock()
        _conv_locks[conversation_id] = lock
    return lock


def register_eval_api_key(conversation_id: str, api_key: str) -> None:
    _eval_api_keys[conversation_id] = api_key


def get_eval_api_key(conversation_id: str) -> str | None:
    return _eval_api_keys.get(conversation_id)


def _add_timeline(
    db: Session,
    shipment_id: int,
    conversation_id: str | None,
    awb: str,
    event_type: str,
    summary: str,
    details: dict[str, Any] | None = None,
) -> None:
    db.add(
        TimelineEvent(
            shipment_id=shipment_id,
            conversation_id=conversation_id,
            awb=awb,
            event_type=event_type,
            summary=scrub_log_text(summary),
            details_json=json_dumps(details or {}),
        )
    )


def _add_message(
    db: Session,
    conversation: Conversation,
    sender: str,
    text: str,
) -> None:
    now = utcnow()
    db.add(
        Message(
            conversation_id=conversation.id,
            sender=sender,
            text=text,
            language=conversation.language,
            created_at=now,
        )
    )
    if sender == "customer":
        conversation.last_customer_message_at = now
    elif sender in ("agent", "ops"):
        conversation.last_agent_message_at = now


def is_phone_opted_out(db: Session, tenant_id: str, phone_hash: str | None) -> bool:
    if not phone_hash:
        return False
    return (
        db.query(OptedOutPhone)
        .filter(OptedOutPhone.tenant_id == tenant_id, OptedOutPhone.phone_hash == phone_hash)
        .first()
        is not None
    )


def record_phone_opt_out(db: Session, tenant_id: str, phone_hash: str | None, awb: str) -> None:
    if not phone_hash:
        return
    if not is_phone_opted_out(db, tenant_id, phone_hash):
        db.add(OptedOutPhone(tenant_id=tenant_id, phone_hash=phone_hash, awb=awb))


def upsert_shipment_from_ndr(
    db: Session,
    ndr: dict[str, Any],
    tenant_id: str,
) -> tuple[Shipment, bool]:
    awb = str(ndr["awb"])
    ndr_id = str(ndr.get("ndr_id") or f"NDR-{awb}")
    existing = db.query(Shipment).filter(Shipment.ndr_id == ndr_id).first()
    if existing:
        return existing, False
    existing_awb = db.query(Shipment).filter(Shipment.awb == awb).first()
    if existing_awb:
        return existing_awb, False

    customer = ndr.get("customer") or {}
    address = ndr.get("address") or {}
    shipment = Shipment(
        awb=awb,
        ndr_id=ndr_id,
        tenant_id=tenant_id,
        brand=ndr.get("brand") or "Dellivery Partner",
        reason_code=ndr.get("reason_code") or "CUSTOMER_NOT_REACHABLE",
        courier_remark=ndr.get("courier_remark"),
        attempt_no=int(ndr.get("attempt_no") or 1),
        attempted_at=ndr.get("attempted_at"),
        payment_mode=ndr.get("payment_mode") or "COD",
        cod_amount=ndr.get("cod_amount"),
        customer_name=customer.get("name"),
        customer_phone_hash=hash_phone(customer.get("phone")),
        preferred_language=customer.get("preferred_language"),
        address_line1=address.get("line1"),
        address_city=address.get("city"),
        address_pincode=address.get("pincode"),
        items_json=json_dumps(ndr.get("items") or []),
        status=ndr.get("status") or "open",
    )
    db.add(shipment)
    db.flush()
    _add_timeline(
        db,
        shipment.id,
        None,
        awb,
        "ndr_ingested",
        f"NDR ingested ({shipment.reason_code})",
        {"ndr_id": ndr_id, "reason_code": shipment.reason_code, "brand": shipment.brand},
    )
    return shipment, True


def _brand_opts(brand: str | None) -> dict[str, Any]:
    """Hook for per-brand config (loaded from config/brands.json if present)."""
    settings = get_settings()
    defaults: dict[str, Any] = {
        "tone": "friendly",
        "allowed_actions": list(ALL_ACTIONS),
        "languages": ["en", "hinglish", "hi", "ta"],
        "ops_phone": settings.ops_contact_phone,
        "ops_email": settings.ops_contact_email,
    }
    try:
        from app.config import load_brand_config  # added in Gate 5

        override = load_brand_config(brand or "Default")
        if isinstance(override, dict):
            defaults.update({k: v for k, v in override.items() if v is not None})
    except (ImportError, AttributeError):
        pass
    return defaults


def _opening_template_key(reason_code: str) -> str:
    return {
        "CUSTOMER_NOT_REACHABLE": "open_not_reachable",
        "ADDRESS_ISSUE": "open_address_issue",
        "COD_NOT_READY": "open_cod_not_ready",
        "FUTURE_DELIVERY_REQUESTED": "open_future_delivery",
        "CUSTOMER_REFUSED": "open_refused",
    }.get(reason_code, "open_not_reachable")


def _dates_str(now_fn: Callable[[], datetime] | None = None) -> str:
    return ", ".join(d.strftime("%a %d %b") for d in valid_delivery_dates(now_fn)[:3])


def _build_masker(conv: Conversation, shipment: Shipment) -> PIIMasker:
    phones = list(_known_phones_mem.get(conv.id, []))
    addrs = [a for a in (shipment.address_line1,) if a]
    pins = [p for p in (shipment.address_pincode,) if p]
    return PIIMasker(
        customer_name=shipment.customer_name,
        known_phones=phones,
        known_addresses=addrs,
        known_pincodes=pins,
    )


def start_conversation(
    db: Session,
    ndr: dict[str, Any],
    tenant_id: str,
    api_key: str | None = None,
    now_fn: Callable[[], datetime] | None = None,
) -> tuple[Conversation, list[str]]:
    shipment, _ = upsert_shipment_from_ndr(db, ndr, tenant_id)
    brand_cfg = _brand_opts(shipment.brand)
    lang = detect_language(
        "",
        preferred_language=shipment.preferred_language,
        allowed_languages=brand_cfg["languages"],
    )

    conv_id = f"conv-{uuid.uuid4().hex[:12]}"
    suppressed = is_phone_opted_out(db, tenant_id, shipment.customer_phone_hash)
    conv = Conversation(
        id=conv_id,
        shipment_id=shipment.id,
        awb=shipment.awb,
        ndr_id=shipment.ndr_id,
        tenant_id=tenant_id,
        state="opted_out" if suppressed else "active",
        language=lang,
        outcome_action="opt_out" if suppressed else None,
        resolved_at=utcnow() if suppressed else None,
    )
    db.add(conv)
    db.flush()

    if api_key:
        register_eval_api_key(conv.id, api_key)
    raw_phone = (ndr.get("customer") or {}).get("phone")
    if raw_phone:
        _known_phones_mem[conv.id] = [str(raw_phone)]

    if suppressed:
        _add_timeline(
            db,
            shipment.id,
            conv.id,
            shipment.awb,
            "opt_out",
            "Suppressed outreach (phone previously opted out)",
            {"cross_shipment_suppression": True},
        )
        db.commit()
        return conv, []

    greeting = render(
        _opening_template_key(shipment.reason_code),
        lang,
        tone=brand_cfg["tone"],
        brand=shipment.brand,
        awb=shipment.awb,
        dates=_dates_str(now_fn),
    )
    _add_message(db, conv, "agent", greeting)
    _add_timeline(
        db,
        shipment.id,
        conv.id,
        shipment.awb,
        "message_out",
        "Initial outreach sent",
        {"reason_code": shipment.reason_code, "language": lang},
    )
    db.commit()
    return conv, [greeting]


def _verify_write_in_shipment(action: str, ship_data: dict[str, Any], payload: dict[str, Any]) -> bool:
    if action == "reattempt":
        nxt = ship_data.get("next_attempt") or {}
        return nxt.get("date") == payload.get("date") and nxt.get("slot") == payload.get("slot")
    if action == "address_update":
        addr = ship_data.get("address") or {}
        return str(addr.get("pincode") or "") == str(payload.get("pincode") or "")
    if action == "prepaid":
        return "PREPAID" in str(ship_data.get("payment_mode") or "").upper()
    if action == "rto":
        return "RTO" in str(ship_data.get("status") or "").upper()
    if action == "opt_out":
        return bool(ship_data.get("opted_out"))
    return False


async def _execute_tms_write(
    db: Session,
    conv: Conversation,
    action: str,
    payload: dict[str, Any],
    client: TMSClient,
) -> tuple[bool, TMSCallResult | None]:
    """Persist WriteAttempt + Idempotency-Key BEFORE sending; verify via GET shipment if ambiguous."""
    idem_key = compute_idempotency_key(conv.tenant_id, conv.ndr_id, action, payload)
    attempt = db.query(WriteAttempt).filter(WriteAttempt.idempotency_key == idem_key).first()
    if attempt is None:
        attempt = WriteAttempt(
            conversation_id=conv.id,
            awb=conv.awb,
            ndr_id=conv.ndr_id,
            action=action,
            idempotency_key=idem_key,
            payload_json=json_dumps(payload),
            status="pending",
            attempts=0,
        )
        db.add(attempt)
        db.commit()

    if attempt.status == "succeeded":
        return True, None

    _add_timeline(
        db,
        conv.shipment_id,
        conv.id,
        conv.awb,
        "tms_write_attempt",
        f"TMS write {action}",
        {"action": action, "idempotency_key_prefix": idem_key[:12]},
    )
    db.commit()

    if action == "reattempt":
        res = await client.post_reattempt(conv.awb, payload, idem_key)
    elif action == "address_update":
        res = await client.post_address(conv.awb, payload, idem_key)
    elif action == "prepaid":
        res = await client.post_payment_mode(conv.awb, payload, idem_key)
    elif action == "rto":
        res = await client.post_rto(conv.awb, payload, idem_key)
    elif action == "opt_out":
        res = await client.post_opt_out(conv.awb, idem_key)
    else:
        return False, None

    attempt.attempts += res.attempts
    attempt.http_status = res.status_code

    if res.ok:
        attempt.status = "succeeded"
        attempt.response_json = json_dumps(res.data)
        if action == "reattempt":
            conv.reattempt_committed = True
        _add_timeline(
            db,
            conv.shipment_id,
            conv.id,
            conv.awb,
            "tms_write_result",
            f"TMS {action} succeeded ({res.status_code})",
            {"action": action, "status_code": res.status_code, "attempts": res.attempts, "idempotency_key_prefix": idem_key[:12]},
        )
        db.commit()
        return True, res

    if res.ambiguous:
        check = await client.get_shipment(conv.awb)
        if check.ok and isinstance(check.data, dict) and _verify_write_in_shipment(action, check.data, payload):
            attempt.status = "succeeded"
            attempt.response_json = json_dumps(check.data)
            if action == "reattempt":
                conv.reattempt_committed = True
            _add_timeline(
                db,
                conv.shipment_id,
                conv.id,
                conv.awb,
                "tms_write_result",
                f"TMS {action} verified via GET /shipments after ambiguous POST",
                {"action": action, "attempts": res.attempts, "idempotency_key_prefix": idem_key[:12]},
            )
            db.commit()
            return True, check

    attempt.status = "pending" if res.ambiguous or (res.status_code in (None, 429, 500, 502, 503, 504)) else "failed"
    attempt.error_message = res.error
    _add_timeline(
        db,
        conv.shipment_id,
        conv.id,
        conv.awb,
        "tms_write_result",
        f"TMS {action} pending write ({res.error})" if attempt.status == "pending" else f"TMS {action} failed ({res.error})",
        {"action": action, "status": attempt.status, "error": res.error, "attempts": res.attempts, "idempotency_key_prefix": idem_key[:12]},
    )
    db.commit()
    return False, res


async def retry_pending_writes(
    db: Session,
    client_factory: Callable[[str | None], TMSClient] | None = None,
    limit: int = 20,
) -> dict[str, int]:
    """Retry persisted pending WriteAttempt rows reusing their exact Idempotency-Key."""
    pending = (
        db.query(WriteAttempt)
        .filter(WriteAttempt.status == "pending")
        .order_by(WriteAttempt.updated_at.asc())
        .limit(limit)
        .all()
    )
    succeeded = 0
    still_pending = 0
    for attempt in pending:
        conv = (
            db.query(Conversation).filter(Conversation.id == attempt.conversation_id).first()
            if attempt.conversation_id
            else None
        )
        if conv is None:
            continue
        payload = json.loads(attempt.payload_json) if attempt.payload_json else {}
        api_key = get_eval_api_key(conv.id)
        client = (client_factory or (lambda k: TMSClient(api_key=k)))(api_key)

        # First check GET /v1/shipments/{awb} in case an earlier attempt already landed.
        check = await client.get_shipment(attempt.awb)
        if check.ok and isinstance(check.data, dict) and _verify_write_in_shipment(attempt.action, check.data, payload):
            attempt.status = "succeeded"
            attempt.response_json = json_dumps(check.data)
            if attempt.action == "reattempt":
                conv.reattempt_committed = True
            conv.state = "opted_out" if attempt.action == "opt_out" else "resolved"
            conv.outcome_action = attempt.action
            conv.resolved_at = utcnow()
            conv.pending_action = None
            conv.pending_payload_json = None
            _add_timeline(
                db, conv.shipment_id, conv.id, conv.awb,
                "tms_write_result", f"Pending {attempt.action} verified via GET /shipments",
                {"action": attempt.action, "idempotency_key_prefix": attempt.idempotency_key[:12]},
            )
            db.commit()
            succeeded += 1
            continue

        ok, _res = await _execute_tms_write(db, conv, attempt.action, payload, client)
        if ok:
            if conv.state == "handed_to_ops":
                conv.state = "opted_out" if attempt.action == "opt_out" else "resolved"
                conv.outcome_action = attempt.action
                conv.resolved_at = utcnow()
                conv.pending_action = None
                conv.pending_payload_json = None
                db.commit()
            succeeded += 1
        else:
            still_pending += 1
    return {"retried": len(pending), "succeeded": succeeded, "still_pending": still_pending}


async def _check_pincode_serviceable(
    db: Session,
    conv: Conversation,
    pincode: str,
    client: TMSClient,
) -> tuple[bool, str]:
    """Validate 6-digit format locally, then call GET /v1/pincodes/{pincode}."""
    if len(pincode) != 6 or not pincode.isdigit() or pincode.startswith("0"):
        _add_timeline(
            db,
            conv.shipment_id,
            conv.id,
            conv.awb,
            "pincode_rejected",
            "Rejected invalid pincode format",
            {"reason": "invalid_format", "length": len(pincode)},
        )
        db.commit()
        return False, "invalid_format"

    res = await client.check_pincode(pincode)
    serviceable = False
    if res.ok and isinstance(res.data, dict):
        serviceable = bool(res.data.get("serviceable", False))
    elif res.status_code in (404, 422):
        serviceable = False
    else:
        _add_timeline(
            db,
            conv.shipment_id,
            conv.id,
            conv.awb,
            "pincode_checked",
            f"Pincode check error ({res.error})",
            {"status_code": res.status_code},
        )
        db.commit()
        return False, "check_unavailable"

    _add_timeline(
        db,
        conv.shipment_id,
        conv.id,
        conv.awb,
        "pincode_checked" if serviceable else "pincode_rejected",
        "Pincode serviceable" if serviceable else "Pincode unserviceable",
        {"serviceable": serviceable, "status_code": res.status_code},
    )
    db.commit()
    return serviceable, "ok" if serviceable else "unserviceable"


def send_one_reminder(
    db: Session,
    conv: Conversation,
    now_fn: Callable[[], datetime] | None = None,
) -> str | None:
    """Send at most one reminder for an open, non-taken-over, non-opted-out conversation."""
    if conv.human_takeover or conv.reminder_count >= 1 or conv.state not in OPEN_STATES:
        return None
    shipment = db.query(Shipment).filter(Shipment.id == conv.shipment_id).first()
    if shipment is None:
        return None
    if is_phone_opted_out(db, conv.tenant_id, shipment.customer_phone_hash):
        return None
    brand_cfg = _brand_opts(shipment.brand)
    text = render(
        "reminder",
        conv.language,
        tone=brand_cfg["tone"],
        brand=shipment.brand,
        awb=shipment.awb,
    )
    conv.reminder_count += 1
    conv.reminder_sent_at = utcnow()
    _add_message(db, conv, "agent", text)
    _add_timeline(
        db,
        shipment.id,
        conv.id,
        shipment.awb,
        "reminder_sent",
        "Single reminder sent (1/1)",
        {"reminder_count": conv.reminder_count},
    )
    db.commit()
    return text


async def handle_message(
    db: Session,
    conversation_id: str,
    text: str,
    client_factory: Callable[[str | None], TMSClient] | None = None,
    now_fn: Callable[[], datetime] | None = None,
    llm_transport=None,
) -> list[str]:
    """Full Gate 3 multilingual orchestrator with rules-first, PII-masked Gemini fallback,
    local-only address parsing, pincode checks, explicit confirmation, and idempotent TMS writes.
    """
    lock = get_conversation_lock(conversation_id)
    async with lock:
        conv = db.query(Conversation).filter(Conversation.id == conversation_id).first()
        if conv is None:
            raise KeyError(f"Conversation {conversation_id} not found")
        shipment = db.query(Shipment).filter(Shipment.id == conv.shipment_id).first()
        if shipment is None:
            raise KeyError(f"Shipment for conversation {conversation_id} not found")

        brand_cfg = _brand_opts(shipment.brand)
        tone = brand_cfg["tone"]
        allowed_actions = list(brand_cfg["allowed_actions"])
        allowed_langs = list(brand_cfg["languages"])

        def reply_and_commit(reply_text: str) -> list[str]:
            _add_message(db, conv, "agent", reply_text)
            db.commit()
            return [reply_text]

        # Record inbound message (truncated to safe bound; never logged raw)
        raw_text = (text or "").strip()
        stored_text = raw_text[:MAX_CUSTOMER_TEXT_LEN] + ("…" if len(raw_text) > MAX_CUSTOMER_TEXT_LEN else "")
        _add_message(db, conv, "customer", stored_text)

        # Opted-out conversations are strictly silent forever
        if conv.state == "opted_out" or is_phone_opted_out(db, conv.tenant_id, shipment.customer_phone_hash):
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "rule_applied", "Suppressed reply (opted out)", {"state": conv.state},
            )
            db.commit()
            return []

        # Human takeover pauses automated replies completely
        if conv.human_takeover:
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "rule_applied", "Agent paused (human takeover)", {},
            )
            db.commit()
            return []

        # Already closed due to abuse -> stay silent (do not argue)
        if conv.state == "closed_abuse":
            db.commit()
            return []

        # Safe guards for empty, oversized, emoji-only, or unexpected-script inputs (zero TMS writes)
        if not raw_text:
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "rule_applied", "Empty input safely ignored", {},
            )
            return reply_and_commit(render("ask_repeat", conv.language, tone=tone, awb=conv.awb, dates=_dates_str(now_fn)))

        if len(raw_text) > MAX_CUSTOMER_TEXT_LEN:
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "rule_applied", "Oversized input rejected safely", {"length": len(raw_text)},
            )
            return reply_and_commit(render("ask_repeat", conv.language, tone=tone, awb=conv.awb, dates=_dates_str(now_fn)))

        if not _ALLOWED_SCRIPT_CHAR_RE.search(raw_text) or (
            _UNEXPECTED_SCRIPT_RE.search(raw_text) and not re.search(r"[A-Za-z\u0900-\u097F\u0B80-\u0BFF]", raw_text)
        ):
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "rule_applied", "Emoji-only or unexpected script handled safely", {},
            )
            return reply_and_commit(render("ask_repeat", conv.language, tone=tone, awb=conv.awb, dates=_dates_str(now_fn)))

        # Update language from customer text (respecting brand allowed_languages)
        conv.language = detect_language(
            raw_text,
            preferred_language=conv.language or shipment.preferred_language,
            allowed_languages=allowed_langs,
        )
        lang = conv.language

        _add_timeline(
            db, shipment.id, conv.id, conv.awb,
            "message_in", "Customer message received",
            {"state": conv.state, "language": lang, "length": len(raw_text)},
        )

        # Rules first (address text is parsed 100% locally!)
        rule = classify_with_rules(
            raw_text,
            state=conv.state,
            pending_action=conv.pending_action,
            now_fn=now_fn,
        )
        source = "rule"
        rule_name = rule.rule_name
        confidence = rule.confidence

        # LLM fallback only for unclear NON-ADDRESS messages
        llm_attempted_and_failed = False
        if rule.intent == "unclear" and rule.needs_llm:
            masker = _build_masker(conv, shipment)
            llm_res = await classify_with_llm(
                raw_text,
                masker=masker,
                state=conv.state,
                reason_code=shipment.reason_code,
                conversation_id=conv.id,
                db=db,
                transport=llm_transport,
            )
            if llm_res is not None and llm_res.confidence >= 0.65:
                source = "llm"
                rule_name = "gemini_classifier"
                confidence = llm_res.confidence
                target_d = None
                date_bad = None
                if llm_res.day_offset is not None:
                    dv = resolve_day_offset(llm_res.day_offset, now_fn)
                    target_d = dv.target_date
                    date_bad = dv.reason
                rule = RuleResult(
                    intent=llm_res.intent,
                    rule_name="gemini_classifier",
                    confidence=llm_res.confidence,
                    target_date=target_d,
                    date_invalid_reason=date_bad,
                    slot=llm_res.slot,
                )
                if llm_res.language and llm_res.language in allowed_langs:
                    lang = llm_res.language
                    conv.language = lang
                _add_timeline(
                    db, shipment.id, conv.id, conv.awb,
                    "llm_fallback", f"Gemini classified intent={llm_res.intent}",
                    {"intent": llm_res.intent, "confidence": llm_res.confidence},
                )
            else:
                llm_attempted_and_failed = True
                _add_timeline(
                    db, shipment.id, conv.id, conv.awb,
                    "llm_fallback", "LLM unavailable or low confidence; never guessing",
                    {"confidence": llm_res.confidence if llm_res else None},
                )

        _add_timeline(
            db, shipment.id, conv.id, conv.awb,
            "intent_classified", f"{rule.intent} ({source}:{rule_name})",
            {"intent": rule.intent, "source": source, "rule": rule_name, "confidence": confidence},
        )

        # Build TMS client factory using conversation's eval key (never logged)
        def get_client() -> TMSClient:
            api_key = get_eval_api_key(conv.id)
            return (client_factory or (lambda k: TMSClient(api_key=k)))(api_key)

        # ------------------------------------------------------------------
        # Safety intents that apply in ANY active state
        # ------------------------------------------------------------------
        if rule.intent == "opt_out":
            record_phone_opt_out(db, conv.tenant_id, shipment.customer_phone_hash, conv.awb)
            client = get_client()
            await _execute_tms_write(db, conv, "opt_out", {}, client)
            conv.state = "opted_out"
            conv.outcome_action = "opt_out"
            conv.pending_action = None
            conv.pending_payload_json = None
            conv.resolved_at = utcnow()
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "opt_out", "Customer opted out (cross-shipment hash stored)", {},
            )
            return reply_and_commit(render("opt_out_done", lang, tone=tone))

        if rule.intent == "close_politely":
            conv.state = "closed_abuse"
            conv.outcome_action = "close_politely"
            conv.pending_action = None
            conv.pending_payload_json = None
            conv.resolved_at = utcnow()
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "abuse_closed", "Polite closure on abuse/frustration (no TMS write)", {},
            )
            return reply_and_commit(
                render(
                    "abuse_close",
                    lang,
                    tone=tone,
                    awb=conv.awb,
                    ops_phone=brand_cfg["ops_phone"],
                    ops_email=brand_cfg["ops_email"],
                )
            )

        if rule.intent == "no_promise":
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "rule_applied", "Refused discount/refund/free-delivery demand", {},
            )
            return reply_and_commit(
                render("no_promise", lang, tone=tone, dates=_dates_str(now_fn))
            )

        # ------------------------------------------------------------------
        # Post-booking reattempt protection (sandbox appends duplicate timeline entry!)
        # ------------------------------------------------------------------
        if conv.reattempt_committed and conv.state == "resolved":
            conv.state = "handed_to_ops"
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "handed_to_ops", "Post-booking change handed to ops (avoid double-book)", {},
            )
            return reply_and_commit(render("already_booked_handoff", lang, tone=tone, awb=conv.awb))

        # ------------------------------------------------------------------
        # Confirmation handling
        # ------------------------------------------------------------------
        if conv.state == "awaiting_confirmation" and conv.pending_action and conv.pending_payload_json:
            pending_action = conv.pending_action
            pending_payload = json.loads(conv.pending_payload_json)

            if rule.intent == "confirm_yes":
                _add_timeline(
                    db, shipment.id, conv.id, conv.awb,
                    "confirmation_received", f"Customer confirmed {pending_action}",
                    {"action": pending_action},
                )
                client = get_client()
                ok, _res = await _execute_tms_write(db, conv, pending_action, pending_payload, client)
                if ok:
                    conv.state = "resolved"
                    conv.outcome_action = pending_action
                    conv.resolved_at = utcnow()
                    conv.pending_action = None
                    conv.pending_payload_json = None
                    if pending_action == "reattempt":
                        d_label = format_date_label(date.fromisoformat(pending_payload["date"]))
                        return reply_and_commit(
                            render("done_reattempt", lang, tone=tone, awb=conv.awb, date_label=d_label, slot=pending_payload["slot"])
                        )
                    if pending_action == "address_update":
                        return reply_and_commit(
                            render("done_address", lang, tone=tone, awb=conv.awb, pincode=pending_payload["pincode"])
                        )
                    if pending_action == "prepaid":
                        return reply_and_commit(render("done_prepaid", lang, tone=tone, awb=conv.awb))
                    if pending_action == "rto":
                        return reply_and_commit(render("done_rto", lang, tone=tone, awb=conv.awb))
                else:
                    conv.state = "handed_to_ops"
                    _add_timeline(
                        db, shipment.id, conv.id, conv.awb,
                        "handed_to_ops", f"Write unverified for {pending_action}; escalated to ops", {},
                    )
                    return reply_and_commit(render("handoff_ops", lang, tone=tone, awb=conv.awb))

            if rule.intent == "confirm_no":
                conv.state = "active"
                conv.pending_action = None
                conv.pending_payload_json = None
                _add_timeline(
                    db, shipment.id, conv.id, conv.awb,
                    "rule_applied", "Customer cancelled pending confirmation", {},
                )
                return reply_and_commit(render("cancel_pending", lang, tone=tone, awb=conv.awb))

        # ------------------------------------------------------------------
        # Action intents (enforce per-brand allowed_actions)
        # ------------------------------------------------------------------
        if rule.intent in ALL_ACTIONS and rule.intent not in allowed_actions:
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "rule_applied", f"Blocked disallowed brand action {rule.intent}",
                {"brand": shipment.brand, "allowed_actions": allowed_actions},
            )
            return reply_and_commit(
                render(
                    "action_disabled",
                    lang,
                    tone=tone,
                    brand=shipment.brand,
                    allowed=", ".join(allowed_actions),
                )
            )

        if rule.intent == "multi_intent":
            return reply_and_commit(render("multi_intent_clarify", lang, tone=tone, awb=conv.awb))

        if rule.intent == "bare_yes":
            return reply_and_commit(
                render("ask_clarify_bare_yes", lang, tone=tone, awb=conv.awb, dates=_dates_str(now_fn))
            )

        if rule.intent == "redirect":
            return reply_and_commit(
                render("redirect", lang, tone=tone, brand=shipment.brand, awb=conv.awb, dates=_dates_str(now_fn))
            )

        # --- Prepaid ---
        if rule.intent == "prepaid":
            payload = {"mode": "prepaid"}
            conv.state = "awaiting_confirmation"
            conv.pending_action = "prepaid"
            conv.pending_payload_json = json_dumps(payload)
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "confirmation_requested", "Asked customer to confirm prepaid switch", {},
            )
            return reply_and_commit(render("confirm_prepaid", lang, tone=tone, awb=conv.awb))

        # --- RTO ---
        if rule.intent == "rto":
            payload = {"reason": "customer_refused"}
            conv.state = "awaiting_confirmation"
            conv.pending_action = "rto"
            conv.pending_payload_json = json_dumps(payload)
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "confirmation_requested", "Asked customer to confirm RTO", {},
            )
            return reply_and_commit(render("confirm_rto", lang, tone=tone, awb=conv.awb))

        # --- Address Update (100% local parse + pincode check before confirmation!) ---
        if rule.intent == "address_update":
            prev = (
                json.loads(conv.pending_payload_json)
                if conv.pending_action == "address_update" and conv.pending_payload_json
                else {}
            )
            line1 = rule.address.line1 or prev.get("line1")
            landmark = rule.address.landmark or prev.get("landmark")
            pincode = rule.address.pincode or prev.get("pincode")
            city = shipment.address_city or prev.get("city") or ""

            # If a new pincode was provided, validate format AND check serviceability with TMS
            if rule.address.pincode:
                if rule.address.pincode_invalid_format:
                    conv.state = "awaiting_pincode"
                    conv.pending_action = "address_update"
                    conv.pending_payload_json = json_dumps({"line1": line1, "landmark": landmark, "city": city})
                    _add_timeline(
                        db, shipment.id, conv.id, conv.awb,
                        "pincode_rejected", "Invalid pincode format (expected 6 digits)",
                        {"length": len(rule.address.pincode)},
                    )
                    return reply_and_commit(
                        render("pincode_rejected", lang, tone=tone, pincode=rule.address.pincode)
                    )
                client = get_client()
                serviceable, reason = await _check_pincode_serviceable(db, conv, rule.address.pincode, client)
                if not serviceable:
                    conv.state = "awaiting_pincode"
                    conv.pending_action = "address_update"
                    conv.pending_payload_json = json_dumps({"line1": line1, "landmark": landmark, "city": city})
                    if reason == "check_unavailable":
                        conv.state = "handed_to_ops"
                        return reply_and_commit(render("handoff_ops", lang, tone=tone, awb=conv.awb))
                    return reply_and_commit(
                        render("pincode_rejected", lang, tone=tone, pincode=rule.address.pincode)
                    )

            missing: list[str] = []
            if not line1:
                missing.append("house/flat number")
            if not landmark:
                missing.append("landmark")
            if not pincode:
                missing.append("6-digit pincode")

            if missing:
                conv.state = "awaiting_pincode" if missing == ["6-digit pincode"] else "active"
                conv.pending_action = "address_update"
                conv.pending_payload_json = json_dumps(
                    {"line1": line1, "landmark": landmark, "pincode": pincode, "city": city}
                )
                return reply_and_commit(
                    render("ask_address_details", lang, tone=tone, awb=conv.awb, missing=", ".join(missing))
                )

            payload = {
                "line1": line1,
                "landmark": landmark,
                "city": city,
                "pincode": pincode,
            }
            conv.state = "awaiting_confirmation"
            conv.pending_action = "address_update"
            conv.pending_payload_json = json_dumps(payload)
            _add_timeline(
                db, shipment.id, conv.id, conv.awb,
                "confirmation_requested", "Asked customer to confirm updated address",
                {"pincode_present": True, "landmark_present": True},
            )
            return reply_and_commit(
                render(
                    "confirm_address",
                    lang,
                    tone=tone,
                    awb=conv.awb,
                    line1=line1,
                    landmark=landmark,
                    pincode=pincode,
                )
            )

        # --- Re-attempt ---
        if rule.intent == "reattempt":
            prev = (
                json.loads(conv.pending_payload_json)
                if conv.pending_action == "reattempt" and conv.pending_payload_json
                else {}
            )
            if rule.date_invalid_reason:
                _add_timeline(
                    db, shipment.id, conv.id, conv.awb,
                    "rule_applied", f"Date rejected ({rule.date_invalid_reason})",
                    {"reason": rule.date_invalid_reason},
                )
                tpl_key = "date_rejected_sunday" if rule.date_invalid_reason == "sunday" else "date_rejected_range"
                return reply_and_commit(render(tpl_key, lang, tone=tone, dates=_dates_str(now_fn)))

            target_d = rule.target_date or (date.fromisoformat(prev["date"]) if prev.get("date") else None)
            slot = rule.slot or prev.get("slot")

            if target_d and slot:
                payload = {
                    "date": target_d.isoformat(),
                    "slot": slot,
                    "note": "Rescheduled via NDR rescue chat",
                }
                conv.state = "awaiting_confirmation"
                conv.pending_action = "reattempt"
                conv.pending_payload_json = json_dumps(payload)
                _add_timeline(
                    db, shipment.id, conv.id, conv.awb,
                    "confirmation_requested",
                    "Changed mind: re-confirming re-attempt" if rule.changed_mind else "Asked customer to confirm re-attempt",
                    payload,
                )
                return reply_and_commit(
                    render(
                        "confirm_reattempt",
                        lang,
                        tone=tone,
                        awb=conv.awb,
                        date_label=format_date_label(target_d),
                        slot=slot,
                    )
                )

            if target_d and not slot:
                conv.state = "active"
                conv.pending_action = "reattempt"
                conv.pending_payload_json = json_dumps({"date": target_d.isoformat()})
                return reply_and_commit(
                    render("ask_missing_slot", lang, tone=tone, date_label=format_date_label(target_d))
                )
            if slot and not target_d:
                conv.state = "active"
                conv.pending_action = "reattempt"
                conv.pending_payload_json = json_dumps({"slot": slot})
                return reply_and_commit(
                    render("ask_missing_date", lang, tone=tone, slot=slot, dates=_dates_str(now_fn))
                )
            return reply_and_commit(
                render("ask_missing_reattempt", lang, tone=tone, awb=conv.awb, dates=_dates_str(now_fn))
            )

        # Fallback: unclear message without high-confidence LLM classification -> ask to repeat (never guess)
        if llm_attempted_and_failed:
            return reply_and_commit(
                render("ask_repeat", lang, tone=tone, awb=conv.awb, dates=_dates_str(now_fn))
            )
        return reply_and_commit(
            render("redirect", lang, tone=tone, brand=shipment.brand, awb=conv.awb, dates=_dates_str(now_fn))
        )


# Backwards-compatible alias used by Gate 1/2 tests
handle_message_gate1 = handle_message
