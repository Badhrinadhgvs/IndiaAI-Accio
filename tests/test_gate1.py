from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent.orchestrator import handle_message_gate1, start_conversation
from app.config import get_settings
from app.db import Base
from app.main import app
from app.tms.client import TMSClient

IST = ZoneInfo("Asia/Kolkata")
MON_NOW = lambda: datetime(2026, 12, 21, 12, 0, tzinfo=IST)  # Monday
SAT_NOW = lambda: datetime(2026, 12, 26, 12, 0, tzinfo=IST)  # Saturday


def make_test_session():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)()


SAMPLE_NDR = {
    "ndr_id": "NDRTEST001",
    "awb": "DLVTEST001",
    "brand": "Wakefit",
    "reason_code": "CUSTOMER_NOT_REACHABLE",
    "courier_remark": "No answer",
    "attempt_no": 1,
    "attempted_at": "2026-12-21T06:00:00Z",
    "payment_mode": "COD",
    "cod_amount": 499,
    "customer": {"name": "Aarav Test", "phone": "9876543210", "preferred_language": "en"},
    "address": {"line1": "12 MG Road", "city": "Mumbai", "pincode": "400001"},
    "items": [],
}


@pytest.mark.asyncio
async def test_english_reschedule_requires_confirmation_and_writes_once():
    db = make_test_session()
    bookings: list[tuple[str, dict]] = []
    seen_keys: set[str] = set()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/shipments/DLVTEST001/reattempt"
        key = request.headers.get("Idempotency-Key")
        assert key
        body = __import__("json").loads(request.content)
        if key not in seen_keys:
            seen_keys.add(key)
            bookings.append((key, body))
        return httpx.Response(200, json={"awb": "DLVTEST001", "status": "REATTEMPT_SCHEDULED", "next_attempt": body})

    client = TMSClient(api_key="test-key", transport=httpx.MockTransport(handler))
    conv, opening = start_conversation(db, SAMPLE_NDR, tenant_id="t1", api_key="test-key", now_fn=MON_NOW)
    assert opening and "DLVTEST001" in opening[0]

    # Ask for tomorrow evening -> must NOT write yet
    r1 = await handle_message_gate1(db, conv.id, "Deliver tomorrow evening please", lambda _k: client, now_fn=MON_NOW)
    assert "confirm" in r1[0].lower()
    assert len(bookings) == 0

    # Confirm -> writes exactly once
    r2 = await handle_message_gate1(db, conv.id, "Yes, correct", lambda _k: client, now_fn=MON_NOW)
    assert "confirmed" in r2[0].lower()
    assert len(bookings) == 1
    assert bookings[0][1]["date"] == "2026-12-22"
    assert bookings[0][1]["slot"] == "evening"

    # Second change after commit must hand to ops instead of double-booking
    r3 = await handle_message_gate1(db, conv.id, "Actually move to Wednesday morning", lambda _k: client, now_fn=MON_NOW)
    assert "ops" in r3[0].lower()
    assert len(bookings) == 1


@pytest.mark.asyncio
async def test_sunday_date_is_rejected():
    db = make_test_session()
    conv, _ = start_conversation(db, SAMPLE_NDR, tenant_id="t1", api_key="test-key", now_fn=SAT_NOW)
    replies = await handle_message_gate1(db, conv.id, "Deliver tomorrow morning", now_fn=SAT_NOW)
    assert "sunday" in replies[0].lower()
    assert conv.pending_payload_json is None


@pytest.mark.asyncio
async def test_eval_hooks_respect_enable_flag(monkeypatch):
    monkeypatch.setenv("ENABLE_EVAL_HOOKS", "0")
    get_settings.cache_clear()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
            r = await ac.post("/api/eval/conversations", json={"awb": "X", "tms_api_key": "k"})
            assert r.status_code == 404
    finally:
        get_settings.cache_clear()
