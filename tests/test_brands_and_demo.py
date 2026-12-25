from __future__ import annotations

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent.orchestrator import handle_message, start_conversation
from app.agent.templates import render
from app.config import get_settings, load_brand_config
from app.db import Base
from app.tms.client import (
    PerKeyPriorityRateLimiter,
    TMSClient,
    compute_idempotency_key,
    reset_demo_drop_state,
)
from tests.fake_tms import FakeTMS


def _make_db():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)()


@pytest.mark.asyncio
async def test_brand_config_blocks_disallowed_action_and_applies_tone():
    # Lenskart Lite disables prepaid in config/brands.json and uses formal tone
    cfg = load_brand_config("Lenskart Lite")
    assert cfg["tone"] == "formal"
    assert "prepaid" not in cfg["allowed_actions"]

    db = _make_db()
    fake = FakeTMS(valid_api_keys={"k1"})
    ndr = fake.seed_ndr({
        "ndr_id": "NDRBRAND1",
        "awb": "DLVBRAND1",
        "brand": "Lenskart Lite",
        "reason_code": "COD_NOT_READY",
        "customer": {"name": "Meera", "phone": "9000007771", "preferred_language": "en"},
    })
    conv, opening = start_conversation(db, ndr, tenant_id="t1", api_key="k1")
    assert "Dear Customer" in opening[0]  # formal tone applied

    client = TMSClient(
        base_url="http://fake", api_key="k1",
        transport=fake.make_transport(),
        rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
    )
    replies = await handle_message(db, conv.id, "I want to pay online via UPI", lambda _k: client)
    assert "not enabled" in replies[0].lower() or "isn't enabled" in replies[0].lower()
    assert fake.inspect_shipment("DLVBRAND1").total_commits == 0


def test_hindi_and_tamil_script_templates_across_tones():
    for tone in ("friendly", "formal", "concise"):
        hi = render("open_not_reachable", "hi", tone=tone, brand="boAt", awb="AWB1", dates="Tue 22 Dec")
        ta = render("open_not_reachable", "ta", tone=tone, brand="boAt", awb="AWB1", dates="Tue 22 Dec")
        assert any("\u0900" <= ch <= "\u097F" for ch in hi)
        assert any("\u0B80" <= ch <= "\u0BFF" for ch in ta)


@pytest.mark.asyncio
async def test_demo_drop_one_write_response_results_in_single_booking(monkeypatch):
    monkeypatch.setenv("DEMO_DROP_ONE_WRITE_RESPONSE", "1")
    get_settings.cache_clear()
    reset_demo_drop_state()
    try:
        fake = FakeTMS(valid_api_keys={"k1"})
        fake.seed_ndr({
            "ndr_id": "NDRDEMOFLAG1",
            "awb": "DLVDEMOFLAG1",
            "reason_code": "CUSTOMER_NOT_REACHABLE",
            "customer": {"name": "Demo", "phone": "9000008888", "preferred_language": "en"},
        })

        async def fast_sleep(_d: float) -> None:
            return None

        client = TMSClient(
            base_url="http://fake",
            api_key="k1",
            transport=fake.make_transport(),
            rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
            sleep_fn=fast_sleep,
        )
        payload = {"date": "2026-12-22", "slot": "morning", "note": "demo"}
        idem = compute_idempotency_key("t1", "NDRDEMOFLAG1", "reattempt", payload)
        res = await client.post_reattempt("DLVDEMOFLAG1", payload, idem)

        assert res.ok
        assert res.attempts == 2  # dropped 1st response, retried with identical key!
        audit = fake.audit_summary()
        assert audit["raw_write_calls"] == 2
        assert audit["deduped_write_replays"] == 1
        assert audit["duplicate_bookings_count"] == 0
        assert fake.inspect_shipment("DLVDEMOFLAG1").reattempt_commits == 1
    finally:
        reset_demo_drop_state()
        get_settings.cache_clear()
