from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy.orm import Session

from app.config import get_settings, tenant_id_from_key
from app.db import get_db
from app.tms.intake import ingest_ndr_event

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def _verify_signature(raw_body: bytes, signature: str | None, secret: str) -> bool:
    if not secret:
        return True
    if not signature:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    provided = signature.replace("sha256=", "").strip()
    return hmac.compare_digest(expected, provided)


@router.post("/tms")
async def tms_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    settings = get_settings()
    raw = await request.body()
    if not _verify_signature(raw, x_signature, settings.webhook_secret):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    ndr = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    if not isinstance(ndr, dict) or not ndr.get("awb"):
        raise HTTPException(status_code=400, detail="Missing NDR awb")

    tenant_id = tenant_id_from_key(settings.tms_api_key) if settings.tms_api_key else "default"
    conv, created = ingest_ndr_event(
        db,
        ndr,
        tenant_id=tenant_id,
        api_key=settings.tms_api_key or None,
        source="webhook",
    )
    return {"ok": True, "created": created, "conversation_id": conv.id, "awb": conv.awb}
