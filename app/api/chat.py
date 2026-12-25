from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.agent.orchestrator import handle_message, start_conversation
from app.config import get_settings, tenant_id_from_key
from app.db import get_db
from app.models import Conversation, Message, Shipment
from app.tms.client import TMSClient

router = APIRouter(prefix="/api/chat", tags=["chat"])


class CreateChatRequest(BaseModel):
    reason_code: str = "CUSTOMER_NOT_REACHABLE"
    language: str = "en"
    brand: str = "Wakefit"
    city: str = "Mumbai"
    customer_name: str = "Demo Customer"
    use_sandbox: bool = False


class SendChatMessageRequest(BaseModel):
    text: str


def _serialize_message(m: Message) -> dict[str, Any]:
    return {
        "id": m.id,
        "sender": m.sender,
        "text": m.text,
        "language": m.language,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


def _serialize_chat_conv(conv: Conversation, shipment: Shipment | None) -> dict[str, Any]:
    return {
        "conversation_id": conv.id,
        "awb": conv.awb,
        "brand": shipment.brand if shipment else "Dellivery Partner",
        "reason_code": shipment.reason_code if shipment else "",
        "city": shipment.address_city if shipment else "",
        "state": conv.state,
        "language": conv.language,
        "outcome_action": conv.outcome_action,
        "human_takeover": conv.human_takeover,
        "cod_amount": shipment.cod_amount if shipment else None,
        "updated_at": conv.updated_at.isoformat() if conv.updated_at else None,
    }


@router.get("/conversations")
def list_chat_conversations(db: Session = Depends(get_db)) -> dict[str, Any]:
    rows = (
        db.query(Conversation, Shipment)
        .join(Shipment, Conversation.shipment_id == Shipment.id)
        .order_by(Conversation.updated_at.desc())
        .limit(50)
        .all()
    )
    return {"items": [_serialize_chat_conv(c, s) for c, s in rows]}


@router.post("/conversations")
async def create_chat_conversation(
    body: CreateChatRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    settings = get_settings()
    tenant_id = tenant_id_from_key(settings.tms_api_key) if settings.tms_api_key else "demo"
    api_key = settings.tms_api_key or None

    if body.use_sandbox and settings.tms_api_key:
        tms = TMSClient(api_key=settings.tms_api_key)
        created = await tms.create_sandbox_ndr(body.reason_code, body.language, body.customer_name)
        if not created.ok or not isinstance(created.data, dict):
            raise HTTPException(status_code=502, detail="Sandbox NDR creation failed")
        ndr = created.data
    else:
        suffix = uuid.uuid4().hex[:6].upper()
        ndr = {
            "ndr_id": f"NDRDEMO{suffix}",
            "awb": f"DLVDEMO{suffix}",
            "brand": body.brand,
            "reason_code": body.reason_code,
            "courier_remark": "Demo NDR created from web chat",
            "attempt_no": 1,
            "payment_mode": "COD",
            "cod_amount": 799,
            "customer": {
                "name": body.customer_name,
                "phone": "9000012345",
                "preferred_language": None if body.language == "hinglish" else body.language,
            },
            "address": {
                "line1": "12 Sample Park Road",
                "city": body.city,
                "pincode": "400001",
            },
            "items": [{"sku": "DEMO1", "name": "Demo Item", "qty": 1}],
        }

    conv, _replies = start_conversation(db, ndr, tenant_id=tenant_id, api_key=api_key)
    shipment = db.query(Shipment).filter(Shipment.id == conv.shipment_id).first()
    msgs = db.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.id).all()
    return {
        "conversation": _serialize_chat_conv(conv, shipment),
        "messages": [_serialize_message(m) for m in msgs],
    }


@router.get("/conversations/{conversation_id}")
def get_chat_conversation(conversation_id: str, db: Session = Depends(get_db)) -> dict[str, Any]:
    conv = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    shipment = db.query(Shipment).filter(Shipment.id == conv.shipment_id).first()
    msgs = db.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.id).all()
    return {
        "conversation": _serialize_chat_conv(conv, shipment),
        "messages": [_serialize_message(m) for m in msgs],
    }


@router.post("/conversations/{conversation_id}/messages")
async def send_chat_message(
    conversation_id: str,
    body: SendChatMessageRequest,
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        replies = await handle_message(db, conversation_id, body.text)
    except KeyError:
        raise HTTPException(status_code=404, detail="Conversation not found")
    conv = db.query(Conversation).filter(Conversation.id == conversation_id).first()
    shipment = db.query(Shipment).filter(Shipment.id == conv.shipment_id).first()
    msgs = db.query(Message).filter(Message.conversation_id == conv.id).order_by(Message.id).all()
    return {
        "replies": [{"text": t} for t in replies],
        "conversation": _serialize_chat_conv(conv, shipment),
        "messages": [_serialize_message(m) for m in msgs],
    }
