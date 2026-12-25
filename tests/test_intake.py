from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import get_settings
from app.db import Base, get_db
from app.main import app
from app.models import Conversation, Shipment, TimelineEvent
from app.tms.client import PerKeyPriorityRateLimiter, TMSClient
from app.tms.intake import ingest_ndr_event, poll_once, run_reminder_sweep
from tests.fake_tms import FakeTMS


def _make_session_factory():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)


@pytest.mark.asyncio
async def test_webhook_and_poll_dedupe_by_ndr_id():
    Session = _make_session_factory()
    db = Session()
    fake = FakeTMS(valid_api_keys={"k1"})
    ndr = fake.seed_ndr({
        "ndr_id": "NDRDUP001",
        "awb": "DLVDUP001",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "customer": {"name": "Asha", "phone": "9000001111", "preferred_language": "en"},
    })

    # First via webhook
    c1, created1 = ingest_ndr_event(db, ndr, tenant_id="t1", api_key="k1", source="webhook")
    assert created1 is True

    # Then via polling -> must dedupe by ndr_id!
    client = TMSClient(
        base_url="http://fake",
        api_key="k1",
        transport=fake.make_transport(),
        rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
    )
    new_from_poll = await poll_once(db, client)
    assert new_from_poll == 0
    assert db.query(Shipment).count() == 1
    assert db.query(Conversation).count() == 1
    assert c1.id is not None


@pytest.mark.asyncio
async def test_webhook_endpoint_verifies_hmac_signature(monkeypatch):
    monkeypatch.setenv("WEBHOOK_SECRET", "top-secret-hmac")
    get_settings.cache_clear()
    Session = _make_session_factory()

    def _override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override
    try:
        payload = json.dumps({
            "event": "ndr.created",
            "data": {
                "ndr_id": "NDRWH001",
                "awb": "DLVWH001",
                "reason_code": "COD_NOT_READY",
                "customer": {"name": "Vikram", "phone": "9000002222", "preferred_language": "en"},
            },
        }).encode("utf-8")
        good_sig = hmac.new(b"top-secret-hmac", payload, hashlib.sha256).hexdigest()

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
            r_bad = await ac.post("/webhooks/tms", content=payload, headers={"X-Signature": "wrong"})
            assert r_bad.status_code == 401
            r_ok = await ac.post("/webhooks/tms", content=payload, headers={"X-Signature": good_sig})
            assert r_ok.status_code == 200
            assert r_ok.json()["created"] is True
            # Replay same ndr_id -> created=False
            r_dup = await ac.post("/webhooks/tms", content=payload, headers={"X-Signature": good_sig})
            assert r_dup.status_code == 200
            assert r_dup.json()["created"] is False
    finally:
        app.dependency_overrides.pop(get_db, None)
        get_settings.cache_clear()


def test_reminder_fires_once_then_hands_to_ops_and_skips_takeover_or_opt_out():
    Session = _make_session_factory()
    db = Session()
    t0 = datetime.now(timezone.utc)

    c_silent, _ = ingest_ndr_event(
        db,
        {"ndr_id": "NR1", "awb": "AR1", "reason_code": "CUSTOMER_NOT_REACHABLE", "customer": {"name": "A", "phone": "9000003331", "preferred_language": "en"}},
        tenant_id="t1",
        source="poll",
    )
    c_takeover, _ = ingest_ndr_event(
        db,
        {"ndr_id": "NR2", "awb": "AR2", "reason_code": "CUSTOMER_NOT_REACHABLE", "customer": {"name": "B", "phone": "9000003332", "preferred_language": "en"}},
        tenant_id="t1",
        source="poll",
    )
    c_takeover.human_takeover = True
    c_opt, _ = ingest_ndr_event(
        db,
        {"ndr_id": "NR3", "awb": "AR3", "reason_code": "CUSTOMER_NOT_REACHABLE", "customer": {"name": "C", "phone": "9000003333", "preferred_language": "en"}},
        tenant_id="t1",
        source="poll",
    )
    c_opt.state = "opted_out"
    db.commit()

    # Too early -> nothing sent
    res0 = run_reminder_sweep(db, now=t0 + timedelta(seconds=60), reminder_after_seconds=1800, handoff_after_seconds=3600)
    assert res0 == {"reminded": 0, "handed_off": 0}

    # Past reminder window -> exactly 1 reminder on c_silent only
    res1 = run_reminder_sweep(db, now=t0 + timedelta(seconds=2000), reminder_after_seconds=1800, handoff_after_seconds=3600)
    assert res1 == {"reminded": 1, "handed_off": 0}
    db.refresh(c_silent)
    assert c_silent.reminder_count == 1
    assert c_takeover.reminder_count == 0
    assert c_opt.reminder_count == 0

    # Calling again before handoff window -> NO second reminder!
    res2 = run_reminder_sweep(db, now=t0 + timedelta(seconds=2100), reminder_after_seconds=1800, handoff_after_seconds=3600)
    assert res2 == {"reminded": 0, "handed_off": 0}
    db.refresh(c_silent)
    assert c_silent.reminder_count == 1

    # Past handoff window -> handed_to_ops
    res3 = run_reminder_sweep(db, now=t0 + timedelta(seconds=6000), reminder_after_seconds=1800, handoff_after_seconds=3600)
    assert res3 == {"reminded": 0, "handed_off": 1}
    db.refresh(c_silent)
    assert c_silent.state == "handed_to_ops"
    ev_types = {e.event_type for e in db.query(TimelineEvent).filter(TimelineEvent.conversation_id == c_silent.id).all()}
    assert {"reminder_sent", "handed_to_ops"} <= ev_types
