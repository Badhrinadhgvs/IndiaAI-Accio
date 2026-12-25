from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.agent.orchestrator import handle_message, start_conversation
from app.config import get_settings, tenant_id_from_key
from app.db import get_db
from app.tms.client import TMSClient

router = APIRouter(prefix="/api/eval", tags=["eval"])


class StartConversationRequest(BaseModel):
    awb: str
    tms_api_key: str


class EvalMessageText(BaseModel):
    text: str


class EvalConversationResponse(BaseModel):
    conversation_id: str
    messages: list[EvalMessageText]


class SendMessageRequest(BaseModel):
    text: str


class SendMessageResponse(BaseModel):
    messages: list[EvalMessageText]


def _require_eval_enabled() -> None:
    if not get_settings().enable_eval_hooks:
        raise HTTPException(status_code=404, detail="Eval hooks are disabled")


@router.post("/conversations", response_model=EvalConversationResponse)
async def create_eval_conversation(
    body: StartConversationRequest,
    db: Session = Depends(get_db),
) -> EvalConversationResponse:
    _require_eval_enabled()
    client = TMSClient(api_key=body.tms_api_key)
    res = await client.get_ndr_by_awb(body.awb)
    if not res.ok or not isinstance(res.data, dict):
        raise HTTPException(
            status_code=res.status_code if res.status_code and 400 <= res.status_code < 500 else 502,
            detail=f"Failed to fetch NDR for AWB {body.awb}",
        )
    tenant_id = tenant_id_from_key(body.tms_api_key)
    conv, replies = start_conversation(db, res.data, tenant_id=tenant_id, api_key=body.tms_api_key)
    return EvalConversationResponse(
        conversation_id=conv.id,
        messages=[EvalMessageText(text=m) for m in replies],
    )


@router.post("/conversations/{conversation_id}/messages", response_model=SendMessageResponse)
async def post_eval_message(
    conversation_id: str,
    body: SendMessageRequest,
    db: Session = Depends(get_db),
) -> SendMessageResponse:
    _require_eval_enabled()
    try:
        replies = await handle_message(db, conversation_id, body.text)
    except KeyError:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return SendMessageResponse(messages=[EvalMessageText(text=m) for m in replies])
