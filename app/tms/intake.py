from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from app.agent.orchestrator import (
    OPEN_STATES,
    _add_timeline,
    retry_pending_writes,
    send_one_reminder,
    start_conversation,
    upsert_shipment_from_ndr,
)
from app.config import get_settings, tenant_id_from_key
from app.db import SessionLocal
from app.models import Conversation, PollState, Shipment, utcnow
from app.tms.client import TMSClient

logger = logging.getLogger(__name__)


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def ingest_ndr_event(
    db: Session,
    ndr: dict[str, Any],
    *,
    tenant_id: str,
    api_key: str | None = None,
    source: str = "poll",
) -> tuple[Conversation, bool]:
    """Idempotently ingest an NDR event, deduping by ndr_id across webhook and polling."""
    ndr_id = str(ndr.get("ndr_id") or f"NDR-{ndr['awb']}")
    existing_ship = db.query(Shipment).filter(Shipment.ndr_id == ndr_id).first()
    if existing_ship is not None:
        existing_conv = (
            db.query(Conversation)
            .filter(Conversation.shipment_id == existing_ship.id)
            .order_by(Conversation.created_at.desc())
            .first()
        )
        if existing_conv is not None:
            return existing_conv, False

    shipment, _created = upsert_shipment_from_ndr(db, ndr, tenant_id=tenant_id)
    _add_timeline(
        db,
        shipment.id,
        None,
        shipment.awb,
        "intake_source",
        f"Received via {source}",
        {"source": source, "ndr_id": shipment.ndr_id},
    )
    conv, _replies = start_conversation(db, ndr, tenant_id=tenant_id, api_key=api_key)
    return conv, True


async def poll_once(db: Session, client: TMSClient) -> int:
    """Poll open NDRs at LOW priority (never blocks customer writes) and dedupe by ndr_id."""
    new_count = 0
    seen_total = 0
    status_label = "ok"
    try:
        async for ndr in client.iter_ndrs(status="open", per_page=50):
            seen_total += 1
            _conv, created = ingest_ndr_event(
                db,
                ndr,
                tenant_id=client.tenant_id,
                api_key=client.api_key,
                source="poll",
            )
            if created:
                new_count += 1
    except Exception as exc:
        status_label = f"error:{type(exc).__name__}"
        logger.warning("NDR poll failed: %s", type(exc).__name__)

    state = db.query(PollState).filter(PollState.tenant_id == client.tenant_id).first()
    if state is None:
        state = PollState(tenant_id=client.tenant_id, events_seen=0)
        db.add(state)
    state.last_polled_at = utcnow()
    state.last_status = status_label
    state.events_seen = (state.events_seen or 0) + seen_total
    db.commit()
    return new_count


def run_reminder_sweep(
    db: Session,
    *,
    now: datetime | None = None,
    reminder_after_seconds: int | None = None,
    handoff_after_seconds: int | None = None,
) -> dict[str, int]:
    """Send at most one reminder per silent open conversation, then hand off to ops."""
    settings = get_settings()
    current = _ensure_utc(now or utcnow())
    rem_wait = reminder_after_seconds if reminder_after_seconds is not None else settings.reminder_after_seconds
    handoff_wait = handoff_after_seconds if handoff_after_seconds is not None else settings.ops_handoff_after_seconds

    reminded = 0
    handed_off = 0

    open_convs = (
        db.query(Conversation)
        .filter(
            Conversation.state.in_(OPEN_STATES),
            Conversation.human_takeover.is_(False),
        )
        .all()
    )
    for conv in open_convs:
        last_customer = _ensure_utc(conv.last_customer_message_at)
        last_agent = _ensure_utc(conv.last_agent_message_at) or _ensure_utc(conv.created_at)

        # If customer has replied more recently than the agent, wait for agent flow (not silent)
        if last_customer and last_agent and last_customer > last_agent:
            continue

        if conv.reminder_count == 0 and last_agent:
            elapsed = (current - last_agent).total_seconds()
            if elapsed >= rem_wait:
                sent = send_one_reminder(db, conv)
                if sent:
                    reminded += 1
        elif conv.reminder_count >= 1:
            rem_at = _ensure_utc(conv.reminder_sent_at) or last_agent
            if rem_at and (current - rem_at).total_seconds() >= handoff_wait:
                conv.state = "handed_to_ops"
                _add_timeline(
                    db,
                    conv.shipment_id,
                    conv.id,
                    conv.awb,
                    "handed_to_ops",
                    "No reply after reminder; handed to ops",
                    {"reminder_count": conv.reminder_count},
                )
                handed_off += 1

    db.commit()
    return {"reminded": reminded, "handed_off": handed_off}


async def background_poll_loop(stop_event: asyncio.Event) -> None:
    settings = get_settings()
    if not settings.tms_api_key:
        return
    client = TMSClient(base_url=settings.tms_base_url, api_key=settings.tms_api_key)
    while not stop_event.is_set():
        db = SessionLocal()
        try:
            await poll_once(db, client)
            await retry_pending_writes(db, client_factory=lambda _k: client)
            run_reminder_sweep(db)
        except Exception as exc:
            logger.warning("Background worker error: %s", type(exc).__name__)
        finally:
            db.close()
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=max(5, settings.poll_interval_seconds))
        except asyncio.TimeoutError:
            pass
