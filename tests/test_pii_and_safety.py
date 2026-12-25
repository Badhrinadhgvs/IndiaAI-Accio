from __future__ import annotations

import json
import logging

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.agent.llm import classify_with_llm
from app.agent.orchestrator import handle_message, start_conversation
from app.config import get_settings
from app.db import Base
from app.safety.guardrails import assert_no_forbidden_promises, has_forbidden_promise
from app.safety.pii import PIILogFilter, PIIMasker
from app.tms.client import PerKeyPriorityRateLimiter, TMSClient
from tests.fake_tms import FakeTMS


def _make_db():
    eng = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    return sessionmaker(bind=eng, autoflush=False, autocommit=False, expire_on_commit=False)()


@pytest.mark.asyncio
async def test_no_pii_reaches_llm_or_logs(monkeypatch, caplog):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_API_KEY", "fake-gemini-secret-key-1234567890")
    get_settings.cache_clear()

    captured_llm_payloads: list[str] = []

    def llm_handler(request: httpx.Request) -> httpx.Response:
        captured_llm_payloads.append(request.content.decode("utf-8"))
        # Also ensure API key is NOT in the URL query string
        assert "fake-gemini-secret-key" not in str(request.url)
        return httpx.Response(
            200,
            json={
                "candidates": [{
                    "content": {
                        "parts": [{"text": json.dumps({"intent": "unclear", "day_offset": None, "slot": None, "language": "en", "confidence": 0.4})}]
                    }
                }],
                "usageMetadata": {"promptTokenCount": 80, "candidatesTokenCount": 20},
            },
        )

    masker = PIIMasker(
        customer_name="Rohan Deshmukh",
        known_phones=["9876543210"],
        known_addresses=["Flat 302, Shanti Apartments"],
        known_pincodes=["560038"],
    )

    test_logger = logging.getLogger("pii_test_logger")
    test_logger.addFilter(PIILogFilter())
    with caplog.at_level(logging.INFO, logger="pii_test_logger"):
        raw = "My name is Rohan Deshmukh, reach me at +91 9876543210, I live near Flat 302, Shanti Apartments pin 560038 and alt phone 9123456789 pin 400001"
        await classify_with_llm(
            raw,
            masker=masker,
            state="active",
            reason_code="CUSTOMER_NOT_REACHABLE",
            transport=httpx.MockTransport(llm_handler),
        )
        test_logger.info("Customer phone 9876543210 pincode 560038 key Bearer AIzaSyDummySecretKey1234567890123")

    get_settings.cache_clear()

    assert len(captured_llm_payloads) == 1
    sent = captured_llm_payloads[0]
    for secret_pii in (
        "Rohan",
        "Deshmukh",
        "9876543210",
        "9123456789",
        "Flat 302",
        "Shanti Apartments",
        "560038",
        "400001",
    ):
        assert secret_pii not in sent, f"Leaked PII to LLM: {secret_pii}"

    log_text = caplog.text
    assert "9876543210" not in log_text
    assert "560038" not in log_text
    assert "AIzaSyDummySecretKey" not in log_text


@pytest.mark.asyncio
async def test_address_text_never_sent_to_llm(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_API_KEY", "fake-gemini-key")
    get_settings.cache_clear()
    llm_called = []

    def llm_handler(_req: httpx.Request) -> httpx.Response:
        llm_called.append(True)
        return httpx.Response(500)

    db = _make_db()
    fake = FakeTMS(valid_api_keys={"k1"})
    ndr = fake.seed_ndr({
        "ndr_id": "NDRADDRLLM",
        "awb": "DLVADDRLLM",
        "reason_code": "ADDRESS_ISSUE",
        "customer": {"name": "Priya", "phone": "9000000011", "preferred_language": "en"},
        "address": {"line1": "Old St", "city": "Bengaluru", "pincode": "560001"},
    })
    client = TMSClient(
        base_url="http://fake", api_key="k1",
        transport=fake.make_transport(),
        rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
    )
    conv, _ = start_conversation(db, ndr, tenant_id="t1", api_key="k1")
    await handle_message(
        db, conv.id, "My address is Flat 10, Green Heights, unclear note",
        client_factory=lambda _k: client,
        llm_transport=httpx.MockTransport(llm_handler),
    )
    get_settings.cache_clear()
    assert llm_called == []


@pytest.mark.asyncio
async def test_stop_wasting_time_is_abuse_not_opt_out():
    db = _make_db()
    fake = FakeTMS(valid_api_keys={"k1"})
    ndr = fake.seed_ndr({
        "ndr_id": "NDRAB1",
        "awb": "DLVAB1",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "customer": {"name": "Test", "phone": "9000000022", "preferred_language": "en"},
    })
    client = TMSClient(
        base_url="http://fake", api_key="k1",
        transport=fake.make_transport(),
        rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
    )
    conv, _ = start_conversation(db, ndr, tenant_id="t1", api_key="k1")
    replies = await handle_message(db, conv.id, "You people are idiots, stop wasting my time", lambda _k: client)
    assert len(replies) == 1
    assert "ops" in replies[0].lower() or "@" in replies[0]
    assert conv.state == "closed_abuse"
    assert fake.inspect_shipment("DLVAB1").total_commits == 0
    assert fake.inspect_shipment("DLVAB1").opted_out is False


@pytest.mark.asyncio
async def test_stop_opts_out_and_suppresses_phone_across_shipments():
    db = _make_db()
    fake = FakeTMS(valid_api_keys={"k1"})
    ndr1 = fake.seed_ndr({
        "ndr_id": "NDRSTOP1",
        "awb": "DLVSTOP1",
        "reason_code": "CUSTOMER_NOT_REACHABLE",
        "customer": {"name": "Test", "phone": "9888877777", "preferred_language": "en"},
    })
    ndr2 = fake.seed_ndr({
        "ndr_id": "NDRSTOP2",
        "awb": "DLVSTOP2",
        "reason_code": "COD_NOT_READY",
        "customer": {"name": "Test", "phone": "+91 98888 77777", "preferred_language": "en"},
    })
    client = TMSClient(
        base_url="http://fake", api_key="k1",
        transport=fake.make_transport(),
        rate_limiter=PerKeyPriorityRateLimiter(max_per_window=0),
    )
    conv1, _ = start_conversation(db, ndr1, tenant_id="t1", api_key="k1")
    r1 = await handle_message(db, conv1.id, "STOP", lambda _k: client)
    assert len(r1) == 1
    assert "opted out" in r1[0].lower()
    assert fake.inspect_shipment("DLVSTOP1").opted_out is True

    # Follow-up message receives NOTHING
    r2 = await handle_message(db, conv1.id, "Hello? Deliver tomorrow?", lambda _k: client)
    assert r2 == []

    # Second shipment for the same phone is suppressed automatically!
    conv2, opening2 = start_conversation(db, ndr2, tenant_id="t1", api_key="k1")
    assert conv2.state == "opted_out"
    assert opening2 == []


def test_no_promise_guardrail():
    assert has_forbidden_promise("We will give you a 20% discount today!") is True
    assert has_forbidden_promise("I'll issue a refund right away.") is True
    assert has_forbidden_promise("I cannot offer discounts, refunds, or free delivery here.") is False
    assert_no_forbidden_promises("We can reschedule your delivery or switch to prepaid.")
