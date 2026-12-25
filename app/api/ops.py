from __future__ import annotations

import json
import statistics
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.agent.orchestrator import _add_message, _add_timeline, handle_message, start_conversation
from app.api.auth import require_ops_auth
from app.config import get_settings, load_all_brand_configs, save_brand_config, tenant_id_from_key
from app.db import get_db
from app.models import Conversation, LLMUsage, Message, Shipment, TimelineEvent, WriteAttempt
from app.safety.guardrails import has_forbidden_promise

router = APIRouter(prefix="/api/ops", tags=["ops"], dependencies=[Depends(require_ops_auth)])


class OpsReplyRequest(BaseModel):
    text: str


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _safe_customer_label(name: str | None) -> str:
    if not name:
        return "Customer"
    parts = name.strip().split()
    if len(parts) == 1:
        return parts[0][:1] + "***"
    return f"{parts[0]} {parts[-1][:1]}."


@router.get("/conversations")
def list_ops_conversations(
    state: str | None = Query(default=None),
    brand: str | None = Query(default=None),
    language: str | None = Query(default=None),
    reason_code: str | None = Query(default=None),
    human_takeover: bool | None = Query(default=None),
    q: str | None = Query(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    query = db.query(Conversation, Shipment).join(Shipment, Conversation.shipment_id == Shipment.id)
    if state:
        query = query.filter(Conversation.state == state)
    if brand:
        query = query.filter(Shipment.brand == brand)
    if language:
        query = query.filter(Conversation.language == language)
    if reason_code:
        query = query.filter(Shipment.reason_code == reason_code)
    if human_takeover is not None:
        query = query.filter(Conversation.human_takeover.is_(human_takeover))
    if q:
        like = f"%{q.strip()}%"
        query = query.filter(
            (Conversation.awb.ilike(like))
            | (Shipment.brand.ilike(like))
            | (Shipment.address_city.ilike(like))
            | (Shipment.ndr_id.ilike(like))
        )

    rows = query.order_by(Conversation.updated_at.desc()).limit(200).all()
    items = []
    brands = set()
    for conv, ship in rows:
        brands.add(ship.brand)
        items.append({
            "conversation_id": conv.id,
            "awb": conv.awb,
            "ndr_id": conv.ndr_id,
            "brand": ship.brand,
            "reason_code": ship.reason_code,
            "city": ship.address_city,
            "state": conv.state,
            "language": conv.language,
            "outcome_action": conv.outcome_action,
            "human_takeover": conv.human_takeover,
            "reminder_count": conv.reminder_count,
            "customer_label": _safe_customer_label(ship.customer_name),
            "cod_amount": ship.cod_amount,
            "updated_at": conv.updated_at.isoformat() if conv.updated_at else None,
        })

    all_brands = sorted({b[0] for b in db.query(Shipment.brand).distinct().all() if b[0]})
    return {"items": items, "brands": all_brands}


@router.get("/conversations/{conversation_id}")
def get_ops_conversation(conversation_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    conv = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    ship = db.query(Shipment).filter(Shipment.id == conv.shipment_id).first()
    msgs = db.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.id).all()
    events = (
        db.query(TimelineEvent)
        .filter(TimelineEvent.shipment_id == conv.shipment_id)
        .order_by(TimelineEvent.id)
        .all()
    )
    writes = (
        db.query(WriteAttempt)
        .filter(WriteAttempt.awb == conv.awb)
        .order_by(WriteAttempt.id)
        .all()
    )
    llm_rows = db.query(LLMUsage).filter(LLMUsage.conversation_id == conv.id).all()

    return {
        "conversation": {
            "conversation_id": conv.id,
            "awb": conv.awb,
            "ndr_id": conv.ndr_id,
            "brand": ship.brand if ship else "",
            "reason_code": ship.reason_code if ship else "",
            "city": ship.address_city if ship else "",
            "cod_amount": ship.cod_amount if ship else None,
            "customer_label": _safe_customer_label(ship.customer_name if ship else None),
            "state": conv.state,
            "language": conv.language,
            "outcome_action": conv.outcome_action,
            "human_takeover": conv.human_takeover,
            "reminder_count": conv.reminder_count,
            "reattempt_committed": conv.reattempt_committed,
            "created_at": conv.created_at.isoformat() if conv.created_at else None,
            "resolved_at": conv.resolved_at.isoformat() if conv.resolved_at else None,
        },
        "messages": [
            {
                "id": m.id,
                "sender": m.sender,
                "text": m.text,
                "language": m.language,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in msgs
        ],
        "timeline": [
            {
                "id": e.id,
                "event_type": e.event_type,
                "summary": e.summary,
                "details": json.loads(e.details_json) if e.details_json else {},
                "created_at": e.created_at.isoformat() if e.created_at else None,
            }
            for e in events
        ],
        "write_attempts": [
            {
                "id": w.id,
                "action": w.action,
                "idempotency_key_prefix": w.idempotency_key[:12],
                "status": w.status,
                "http_status": w.http_status,
                "attempts": w.attempts,
                "error_message": w.error_message,
                "updated_at": w.updated_at.isoformat() if w.updated_at else None,
            }
            for w in writes
        ],
        "llm_cost_inr": round(sum(r.cost_inr for r in llm_rows), 4),
    }


@router.post("/conversations/{conversation_id}/takeover")
def takeover_conversation(conversation_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    conv = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.human_takeover = True
    _add_timeline(
        db, conv.shipment_id, conv.id, conv.awb,
        "human_takeover", "Human operator took over (agent paused)", {},
    )
    db.commit()
    return {"ok": True, "human_takeover": True}


@router.post("/conversations/{conversation_id}/release")
def release_conversation(conversation_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    conv = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv.human_takeover = False
    _add_timeline(
        db, conv.shipment_id, conv.id, conv.awb,
        "human_released", "Released conversation back to agent", {},
    )
    db.commit()
    return {"ok": True, "human_takeover": False}


@router.post("/conversations/{conversation_id}/reply")
def ops_manual_reply(
    conversation_id: str,
    body: OpsReplyRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    conv = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    if conv.state == "opted_out":
        raise HTTPException(status_code=409, detail="Customer opted out — messaging blocked")
    if has_forbidden_promise(body.text):
        raise HTTPException(
            status_code=422,
            detail="Message blocked: cannot promise refunds, discounts, or free delivery",
        )
    if not conv.human_takeover:
        conv.human_takeover = True
        _add_timeline(
            db, conv.shipment_id, conv.id, conv.awb,
            "human_takeover", "Auto-paused agent on manual ops reply", {},
        )
    _add_message(db, conv, "ops", body.text.strip())
    _add_timeline(
        db, conv.shipment_id, conv.id, conv.awb,
        "message_out", "Manual ops message sent", {"sender": "ops"},
    )
    db.commit()
    return {"ok": True, "human_takeover": conv.human_takeover}


@router.get("/metrics")
def get_ops_metrics(db: Session = Depends(get_db)) -> dict[str, Any]:
    convs = db.query(Conversation).all()
    contacted = sum(1 for c in convs if c.last_agent_message_at is not None)
    resolved_states = {"resolved", "opted_out", "closed_abuse"}
    resolved = sum(1 for c in convs if c.state in resolved_states)
    rescued = sum(1 for c in convs if c.outcome_action in ("reattempt", "address_update", "prepaid"))
    rto = sum(1 for c in convs if c.outcome_action == "rto")
    opted_out = sum(1 for c in convs if c.state == "opted_out")
    closed_abuse = sum(1 for c in convs if c.state == "closed_abuse")
    handed_to_ops = sum(1 for c in convs if c.state == "handed_to_ops")
    human_takeover_active = sum(1 for c in convs if c.human_takeover)

    durations: list[float] = []
    for c in convs:
        if c.resolved_at and c.created_at:
            dt = (_ensure_utc(c.resolved_at) - _ensure_utc(c.created_at)).total_seconds()
            if dt >= 0:
                durations.append(dt)

    llm_rows = db.query(LLMUsage).all()
    total_cost_inr = sum(r.cost_inr for r in llm_rows)
    pending_writes = db.query(WriteAttempt).filter(WriteAttempt.status == "pending").count()

    return {
        "total_conversations": len(convs),
        "contacted": contacted,
        "resolved": resolved,
        "rescued": rescued,
        "rescued_pct": round((rescued / contacted) * 100.0, 1) if contacted else 0.0,
        "rto": rto,
        "opted_out": opted_out,
        "closed_abuse": closed_abuse,
        "handed_to_ops": handed_to_ops,
        "human_takeover_active": human_takeover_active,
        "pending_writes": pending_writes,
        "median_time_to_resolve_seconds": round(statistics.median(durations), 1) if durations else 0.0,
        "avg_time_to_resolve_seconds": round(statistics.mean(durations), 1) if durations else 0.0,
        "llm_calls": len(llm_rows),
        "llm_cost_inr_total": round(total_cost_inr, 4),
        "llm_cost_inr_per_rescue": round(total_cost_inr / max(1, rescued), 4),
    }


@router.post("/seed-demo")
async def seed_demo_data(db: Session = Depends(get_db)) -> dict[str, Any]:
    """Seed realistic multilingual demo conversations (offline, no real TMS writes)."""
    settings = get_settings()
    tenant_id = tenant_id_from_key(settings.tms_api_key) if settings.tms_api_key else "demo"
    samples = [
        ("Wakefit", "CUSTOMER_NOT_REACHABLE", "hinglish", "Mumbai", "Aarav S.", "kal nahi, parso shaam ko bhejo"),
        ("boAt", "COD_NOT_READY", "hi", "Delhi", "Priya V.", "ऑनलाइन भुगतान करना है"),
        ("Mamaearth", "ADDRESS_ISSUE", "ta", "Chennai", "Karthik R.", None),
        ("Plum", "CUSTOMER_REFUSED", "en", "Pune", "Neha K.", "stop wasting my time, useless service"),
        ("Snitch", "FUTURE_DELIVERY_REQUESTED", "en", "Bengaluru", "Rohan M.", "deliver on Sunday morning"),
    ]
    created_ids: list[str] = []
    for brand, reason, lang, city, name, first_turn in samples:
        suf = uuid.uuid4().hex[:6].upper()
        ndr = {
            "ndr_id": f"NDRSEED{suf}",
            "awb": f"DLVSEED{suf}",
            "brand": brand,
            "reason_code": reason,
            "cod_amount": 649,
            "customer": {"name": name, "phone": "9000099999", "preferred_language": None if lang == "hinglish" else lang},
            "address": {"line1": "10 Demo Road", "city": city, "pincode": "400001"},
        }
        conv, _ = start_conversation(db, ndr, tenant_id=tenant_id)
        if first_turn:
            await handle_message(db, conv.id, first_turn)
        created_ids.append(conv.id)
    return {"ok": True, "created": len(created_ids), "conversation_ids": created_ids}


class BrandConfigUpdate(BaseModel):
    tone: str = "friendly"
    allowed_actions: list[str]
    languages: list[str]


@router.get("/brands")
def get_brands() -> dict[str, Any]:
    return {"brands": load_all_brand_configs()}


@router.put("/brands/{brand}")
def update_brand(brand: str, body: BrandConfigUpdate) -> dict[str, Any]:
    if body.tone not in ("friendly", "formal", "concise"):
        raise HTTPException(status_code=422, detail="tone must be friendly, formal, or concise")
    saved = save_brand_config(brand, body.model_dump())
    return {"ok": True, "brand": brand, "config": saved}

