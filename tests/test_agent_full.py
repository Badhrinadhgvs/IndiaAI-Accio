from __future__ import annotations

import json
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent.orchestrator import handle_message, send_one_reminder, start_conversation
from app.config import get_settings
from app.db import Base
from app.models import LLMUsage, TimelineEvent
from app.tms.client import PerKeyPriorityRateLimiter, TMSClient
from tests.fake_tms import FakeTMS

IST = ZoneInfo("Asia/Kolkata")
MON_NOW = lambda: datetime(2026, 12, 21, 12, 0, tzinfo=IST)


def _make_db():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)()


def _make_client(fake: FakeTMS) -> TMSClient:
    return TMSClient(
        base_url="http://fake",
        api_key="k1",
        transport=fake.make_transport(),
        rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
    )


@pytest.mark.asyncio
async def test_address_update_rejects_bad_and_unserviceable_pincode_then_commits():
    db = _make_db()
    fake = FakeTMS(valid_api_keys={"k1"}, unserviceable_pincodes={"560999"})
    ndr = fake.seed_ndr({
        "ndr_id": "NDRADDR1",
        "awb": "DLVADDR1",
        "reason_code": "ADDRESS_ISSUE",
        "customer": {"name": "Asha", "phone": "9000000101", "preferred_language": "en"},
        "address": {"line1": "Old Addr", "city": "Bengaluru", "pincode": "560001"},
    })
    client = _make_client(fake)
    conv, _ = start_conversation(db, ndr, tenant_id="t1", api_key="k1", now_fn=MON_NOW)

    # 5-digit typo rejected without committing
    r1 = await handle_message(db, conv.id, "Flat 5, Oak Apt, near BDA Complex, pin 56003", lambda _k: client, now_fn=MON_NOW)
    assert "pincode" in r1[0].lower()
    assert fake.inspect_shipment("DLVADDR1").total_commits == 0

    # Unserviceable 6-digit pincode rejected via GET /v1/pincodes/560999
    r2 = await handle_message(db, conv.id, "560999", lambda _k: client, now_fn=MON_NOW)
    assert "service" in r2[0].lower() or "pincode" in r2[0].lower()
    assert fake.inspect_shipment("DLVADDR1").total_commits == 0

    # Valid serviceable pincode -> asks confirmation (no write yet!)
    r3 = await handle_message(db, conv.id, "560038", lambda _k: client, now_fn=MON_NOW)
    assert "confirm" in r3[0].lower()
    assert "560038" in r3[0]
    assert fake.inspect_shipment("DLVADDR1").total_commits == 0

    # Confirm -> writes address with city from shipment record
    r4 = await handle_message(db, conv.id, "Yes", lambda _k: client, now_fn=MON_NOW)
    assert "confirmed" in r4[0].lower()
    ship = fake.inspect_shipment("DLVADDR1")
    assert ship.address_commits == 1
    assert ship.address["pincode"] == "560038"
    assert ship.address["city"] == "Bengaluru"
    assert ship.address["landmark"] == "BDA Complex"


@pytest.mark.asyncio
async def test_all_five_reasons_and_four_languages():
    db = _make_db()
    fake = FakeTMS(valid_api_keys={"k1"})
    cases = [
        ("CUSTOMER_NOT_REACHABLE", "en"),
        ("ADDRESS_ISSUE", "hinglish"),
        ("COD_NOT_READY", "hi"),
        ("FUTURE_DELIVERY_REQUESTED", "ta"),
        ("CUSTOMER_REFUSED", "en"),
    ]
    for i, (reason, lang) in enumerate(cases):
        ndr = fake.seed_ndr({
            "ndr_id": f"NDRALL{i}",
            "awb": f"DLVALL{i}",
            "reason_code": reason,
            "customer": {"name": "User", "phone": f"900000020{i}", "preferred_language": lang},
        })
        conv, opening = start_conversation(db, ndr, tenant_id="t1", api_key="k1", now_fn=MON_NOW)
        assert len(opening) == 1
        assert f"DLVALL{i}" in opening[0]
        if lang == "hi":
            assert any("\u0900" <= ch <= "\u097F" for ch in opening[0])
        if lang == "ta":
            assert any("\u0B80" <= ch <= "\u0BFF" for ch in opening[0])


@pytest.mark.asyncio
async def test_one_reminder_only_and_decision_trace():
    db = _make_db()
    fake = FakeTMS(valid_api_keys={"k1"})
    ndr = fake.seed_ndr({
        "ndr_id": "NDRREM1",
        "awb": "DLVREM1",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "customer": {"name": "Test", "phone": "9000000301", "preferred_language": "en"},
    })
    client = _make_client(fake)
    conv, _ = start_conversation(db, ndr, tenant_id="t1", api_key="k1", now_fn=MON_NOW)

    first = send_one_reminder(db, conv, now_fn=MON_NOW)
    second = send_one_reminder(db, conv, now_fn=MON_NOW)
    assert first is not None and "reminder" in first.lower()
    assert second is None  # strictly one reminder

    await handle_message(db, conv.id, "kal nahi, parso shaam", lambda _k: client, now_fn=MON_NOW)
    events = [e.event_type for e in db.query(TimelineEvent).filter(TimelineEvent.conversation_id == conv.id).all()]
    assert "reminder_sent" in events
    assert "message_in" in events
    assert "intent_classified" in events
    assert "confirmation_requested" in events


@pytest.mark.asyncio
async def test_gemini_fallback_tracks_cost_and_degrades_gracefully(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_API_KEY", "fake-gemini-key")
    get_settings.cache_clear()

    def ok_llm(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "candidates": [{
                    "content": {
                        "parts": [{"text": json.dumps({"intent": "prepaid", "day_offset": None, "slot": None, "language": "en", "confidence": 0.91})}]
                    }
                }],
                "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 30},
            },
        )

    db = _make_db()
    fake = FakeTMS(valid_api_keys={"k1"})
    ndr = fake.seed_ndr({
        "ndr_id": "NDRLLM1",
        "awb": "DLVLLM1",
        "reason_code": "COD_NOT_READY",
        "customer": {"name": "Test", "phone": "9000000401", "preferred_language": "en"},
    })
    client = _make_client(fake)
    conv, _ = start_conversation(db, ndr, tenant_id="t1", api_key="k1", now_fn=MON_NOW)

    # Ambiguous message with no clear keyword rule -> triggers Gemini fallback
    r1 = await handle_message(
        db, conv.id, "I would rather transfer digitally if possible",
        client_factory=lambda _k: client,
        now_fn=MON_NOW,
        llm_transport=httpx.MockTransport(ok_llm),
    )
    assert "prepaid" in r1[0].lower()
    assert conv.pending_action == "prepaid"
    usage = db.query(LLMUsage).filter(LLMUsage.conversation_id == conv.id).all()
    assert len(usage) == 1
    assert usage[0].cost_inr > 0

    # LLM down -> clear rule reply still works!
    def dead_llm(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    r2 = await handle_message(
        db, conv.id, "Yes",
        client_factory=lambda _k: client,
        now_fn=MON_NOW,
        llm_transport=httpx.MockTransport(dead_llm),
    )
    assert "confirmed" in r2[0].lower()
    assert fake.inspect_shipment("DLVLLM1").payment_mode == "PREPAID"
    get_settings.cache_clear()
