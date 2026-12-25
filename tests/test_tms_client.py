from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import email.utils

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent.orchestrator import handle_message_gate1, start_conversation
from app.db import Base
from app.tms.client import (
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PerKeyPriorityRateLimiter,
    TMSClient,
    compute_idempotency_key,
    parse_retry_after,
)
from tests.fake_tms import FakeTMS, FaultConfig


def _make_db():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)()


@pytest.mark.asyncio
async def test_retries_on_500_and_recovers():
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json={"awb": "A1", "status": "NDR"})

    sleeps: list[float] = []

    async def fake_sleep(d: float) -> None:
        sleeps.append(d)

    client = TMSClient(
        base_url="http://fake",
        api_key="k1",
        transport=httpx.MockTransport(handler),
        rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
        sleep_fn=fake_sleep,
        backoff_base=0.1,
    )
    res = await client.get_shipment("A1")
    assert res.ok
    assert calls == 3
    assert len(sleeps) == 2


@pytest.mark.asyncio
async def test_honours_429_retry_after_seconds_and_http_date():
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "1.5"})
        return httpx.Response(200, json={"ok": True})

    sleeps: list[float] = []

    async def fake_sleep(d: float) -> None:
        sleeps.append(d)

    client = TMSClient(
        base_url="http://fake",
        api_key="k1",
        transport=httpx.MockTransport(handler),
        rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
        sleep_fn=fake_sleep,
    )
    res = await client.get_shipment("A1")
    assert res.ok
    assert sleeps == [1.5]

    future = datetime.now(timezone.utc) + timedelta(seconds=5)
    parsed = parse_retry_after(email.utils.format_datetime(future))
    assert parsed is not None and 3.0 <= parsed <= 6.0


@pytest.mark.asyncio
async def test_per_key_rate_limiter_isolates_keys():
    fake_now = [0.0]

    def clock():
        return fake_now[0]

    async def sleep(d: float):
        fake_now[0] += d

    limiter = PerKeyPriorityRateLimiter(max_per_window=2, window_seconds=60.0, clock_fn=clock, sleep_fn=sleep)
    await limiter.acquire("key_a", PRIORITY_HIGH)
    await limiter.acquire("key_a", PRIORITY_HIGH)
    assert fake_now[0] == 0.0

    # Key B is isolated and must NOT wait
    await limiter.acquire("key_b", PRIORITY_HIGH)
    assert fake_now[0] == 0.0

    # Key A's 3rd call must wait until the 60s window frees up
    await limiter.acquire("key_a", PRIORITY_HIGH)
    assert fake_now[0] >= 60.0


@pytest.mark.asyncio
async def test_write_priority_runs_before_polling():
    fake_now = [0.0]
    order: list[str] = []

    def clock():
        return fake_now[0]

    async def sleep(d: float):
        # Yield first so concurrent HIGH-priority waiter can enqueue during LOW's wait window
        await asyncio.sleep(0)
        fake_now[0] += d
        await asyncio.sleep(0)

    limiter = PerKeyPriorityRateLimiter(max_per_window=1, window_seconds=1.0, clock_fn=clock, sleep_fn=sleep)
    # Consume the initial slot
    await limiter.acquire("k", PRIORITY_HIGH)

    async def low_task():
        await limiter.acquire("k", PRIORITY_LOW)
        order.append("poll")

    async def high_task():
        await limiter.acquire("k", PRIORITY_HIGH)
        order.append("write")

    t_low = asyncio.create_task(low_task())
    await asyncio.sleep(0)
    t_high = asyncio.create_task(high_task())
    await asyncio.gather(t_low, t_high)

    assert order == ["write", "poll"]


@pytest.mark.asyncio
async def test_pagination_collects_all_pages_and_guards_cycles():
    fake = FakeTMS(valid_api_keys={"k1"})
    for i in range(12):
        fake.seed_ndr({"ndr_id": f"N{i}", "awb": f"A{i}", "reason_code": "CUSTOMER_NOT_REACHABLE"})

    client = TMSClient(
        base_url="http://fake",
        api_key="k1",
        transport=fake.make_transport(),
        rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
    )
    rows = await client.list_ndrs(status="open", per_page=5)
    assert len(rows) == 12
    assert len({r["ndr_id"] for r in rows}) == 12

    # Cycle guard test
    def cycle_handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [{"ndr_id": "LOOP1"}], "next_page": 1})

    cycle_client = TMSClient(
        base_url="http://fake",
        api_key="k1",
        transport=httpx.MockTransport(cycle_handler),
        rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
    )
    cycled = await cycle_client.list_ndrs(status="open", per_page=1)
    assert len(cycled) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_mode", ["http_502", "read_timeout"])
async def test_lost_write_response_results_in_exactly_one_booking(lost_mode: str):
    fake = FakeTMS(
        faults=FaultConfig(
            fail_500_rate=0.0,
            lose_first_write_per_awb=True,
            lost_response_mode=lost_mode,
        ),
        valid_api_keys={"k1"},
    )
    fake.seed_ndr({
        "ndr_id": "NDRLOST1",
        "awb": "DLVLOST1",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "customer": {"name": "Test", "phone": "9000000001", "preferred_language": "en"},
        "address": {"line1": "1 Rd", "city": "Mumbai", "pincode": "400001"},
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
    payload = {"date": "2026-12-22", "slot": "morning", "note": "test"}
    idem = compute_idempotency_key("t1", "NDRLOST1", "reattempt", payload)
    res = await client.post_reattempt("DLVLOST1", payload, idem)

    assert res.ok
    assert res.attempts == 2
    assert res.idempotency_key == idem
    audit = fake.audit_summary()
    assert audit["injected_lost_responses"] == 1
    assert audit["deduped_write_replays"] == 1
    assert audit["duplicate_bookings_count"] == 0
    assert fake.inspect_shipment("DLVLOST1").reattempt_commits == 1


@pytest.mark.asyncio
async def test_orchestrator_verifies_via_get_shipment_when_post_exhausts_retries():
    fake = FakeTMS(
        faults=FaultConfig(lose_first_write_per_awb=True, lost_response_mode="read_timeout"),
        valid_api_keys={"k1"},
    )
    ndr = fake.seed_ndr({
        "ndr_id": "NDRVER1",
        "awb": "DLVVER1",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "customer": {"name": "Test", "phone": "9000000002", "preferred_language": "en"},
        "address": {"line1": "1 Rd", "city": "Mumbai", "pincode": "400001"},
    })

    async def fast_sleep(_d: float) -> None:
        return None

    # max_retries=0 so POST fails ambiguously immediately after committing server-side!
    client = TMSClient(
        base_url="http://fake",
        api_key="k1",
        max_retries=0,
        transport=fake.make_transport(),
        rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
        sleep_fn=fast_sleep,
    )
    db = _make_db()
    conv, _ = start_conversation(db, ndr, tenant_id="t1", api_key="k1")
    await handle_message_gate1(db, conv.id, "tomorrow morning", lambda _k: client)
    replies = await handle_message_gate1(db, conv.id, "Yes", lambda _k: client)

    assert "confirmed" in replies[0].lower()
    assert conv.state == "resolved"
    assert conv.reattempt_committed is True
    assert fake.inspect_shipment("DLVVER1").reattempt_commits == 1
    assert fake.audit_summary()["duplicate_bookings_count"] == 0
