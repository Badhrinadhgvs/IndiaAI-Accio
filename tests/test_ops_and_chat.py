from __future__ import annotations

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.db import Base, get_db
from app.main import app


def _make_shared_session_factory():
    eng = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)


@pytest.mark.asyncio
async def test_chat_ops_filters_takeover_and_metrics():
    Session = _make_shared_session_factory()

    def _override():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
            # Pages render cleanly
            assert (await ac.get("/")).status_code == 200
            assert (await ac.get("/chat")).status_code == 200
            assert (await ac.get("/ops")).status_code == 200

            # Start demo chat
            r_new = await ac.post("/api/chat/conversations", json={
                "reason_code": "CUSTOMER_NOT_REACHABLE",
                "language": "hinglish",
                "brand": "Wakefit",
            })
            assert r_new.status_code == 200
            cid = r_new.json()["conversation"]["conversation_id"]
            awb = r_new.json()["conversation"]["awb"]

            # Send customer message -> gets confirmation prompt
            r_msg = await ac.post(f"/api/chat/conversations/{cid}/messages", json={"text": "kal nahi, parso shaam"})
            assert r_msg.status_code == 200
            assert r_msg.json()["conversation"]["state"] == "awaiting_confirmation"

            # Ops filters work
            r_list = await ac.get("/api/ops/conversations", params={"brand": "Wakefit", "q": awb})
            assert r_list.status_code == 200
            assert len(r_list.json()["items"]) == 1

            # Decision trace contains message > intent > confirmation_requested
            r_det = await ac.get(f"/api/ops/conversations/{cid}")
            assert r_det.status_code == 200
            ev_types = [e["event_type"] for e in r_det.json()["timeline"]]
            assert "message_in" in ev_types
            assert "intent_classified" in ev_types
            assert "confirmation_requested" in ev_types

            # Human takeover pauses automated replies
            r_to = await ac.post(f"/api/ops/conversations/{cid}/takeover")
            assert r_to.status_code == 200 and r_to.json()["human_takeover"] is True

            r_paused = await ac.post(f"/api/chat/conversations/{cid}/messages", json={"text": "hello?"})
            assert r_paused.status_code == 200
            assert r_paused.json()["replies"] == []

            # Ops manual reply blocks forbidden discount promise
            r_bad_ops = await ac.post(f"/api/ops/conversations/{cid}/reply", json={"text": "We will give you a 20% discount"})
            assert r_bad_ops.status_code == 422

            # Clean manual ops reply succeeds
            r_good_ops = await ac.post(f"/api/ops/conversations/{cid}/reply", json={"text": "Hi, this is Fatima from Dellivery ops."})
            assert r_good_ops.status_code == 200

            # Release resumes agent
            r_rel = await ac.post(f"/api/ops/conversations/{cid}/release")
            assert r_rel.status_code == 200 and r_rel.json()["human_takeover"] is False

            # Metrics endpoint returns all required KPIs
            r_m = await ac.get("/api/ops/metrics")
            assert r_m.status_code == 200
            m = r_m.json()
            assert m["contacted"] == 1
            for k in ("resolved", "rescued", "rescued_pct", "median_time_to_resolve_seconds", "llm_cost_inr_per_rescue"):
                assert k in m
    finally:
        app.dependency_overrides.pop(get_db, None)
