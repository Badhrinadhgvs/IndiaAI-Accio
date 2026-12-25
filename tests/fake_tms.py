from __future__ import annotations

import hashlib
import json
import random
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class FaultConfig:
    fail_500_rate: float = 0.0
    fail_429_rate: float = 0.0
    lose_write_response_rate: float = 0.0
    lose_first_write_per_awb: bool = False
    retry_after_seconds: float = 0.05
    enforce_rate_limit: bool = False
    rate_limit_per_min: int = 30
    seed: int = 42
    # Mode for "lost write response": "http_502" works over real sockets & ASGI; "read_timeout" raises inside MockTransport/ASGITransport
    lost_response_mode: str = "http_502"


@dataclass
class FakeShipment:
    ndr: dict[str, Any]
    status: str = "NDR"
    payment_mode: str = "COD"
    payment_link: str | None = None
    address: dict[str, Any] = field(default_factory=dict)
    next_attempt: dict[str, Any] | None = None
    opted_out: bool = False
    timeline: list[dict[str, Any]] = field(default_factory=list)
    reattempt_commits: int = 0
    address_commits: int = 0
    payment_commits: int = 0
    rto_commits: int = 0
    opt_out_commits: int = 0

    @property
    def total_commits(self) -> int:
        return (
            self.reattempt_commits
            + self.address_commits
            + self.payment_commits
            + self.rto_commits
            + self.opt_out_commits
        )

    def to_shipment_dict(self) -> dict[str, Any]:
        return {
            "awb": self.ndr["awb"],
            "brand": self.ndr.get("brand"),
            "status": self.status,
            "payment_mode": self.payment_mode,
            "cod_amount": self.ndr.get("cod_amount"),
            "address": dict(self.address),
            "next_attempt": dict(self.next_attempt) if self.next_attempt else None,
            "opted_out": self.opted_out,
            "payment_link": self.payment_link,
            "timeline": list(self.timeline),
        }


class FakeTMS:
    """In-memory fake Dellivery TMS implementing all endpoints in docs/tms_api.md
    with fault injection switches and strict duplicate-booking auditing.
    """

    def __init__(
        self,
        faults: FaultConfig | None = None,
        valid_api_keys: set[str] | None = None,
        unserviceable_pincodes: set[str] | None = None,
    ) -> None:
        self.faults = faults or FaultConfig()
        self._rng = random.Random(self.faults.seed)
        self._lock = threading.Lock()
        self.valid_api_keys: set[str] = set(valid_api_keys or {"fake-key"})
        self.unserviceable_pincodes: set[str] = set(unserviceable_pincodes or {"999999", "000000"})

        self.shipments: dict[str, FakeShipment] = {}
        self.ndr_order: list[str] = []
        self.idempotency_store: dict[tuple[str, str, str], tuple[int, dict[str, Any]]] = {}
        self.lost_once_awbs: set[str] = set()
        self.webhooks: list[str] = []
        self._rate_hits: dict[str, list[float]] = {}

        # Audit counters
        self.raw_requests: int = 0
        self.injected_500s: int = 0
        self.injected_429s: int = 0
        self.injected_lost_responses: int = 0
        self.raw_write_calls: int = 0
        self.deduped_write_replays: int = 0
        self.missing_idempotency_keys: int = 0

    def reset_counters(self) -> None:
        with self._lock:
            self.raw_requests = 0
            self.injected_500s = 0
            self.injected_429s = 0
            self.injected_lost_responses = 0
            self.raw_write_calls = 0
            self.deduped_write_replays = 0
            self.missing_idempotency_keys = 0

    def seed_ndr(self, ndr: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            awb = str(ndr["awb"])
            record = dict(ndr)
            record.setdefault("status", "open")
            record.setdefault("payment_mode", "COD")
            record.setdefault("attempt_no", 1)
            record.setdefault("attempted_at", _utc_iso())
            record.setdefault("brand", "Wakefit")
            record.setdefault("cod_amount", 599)
            record.setdefault("customer", {"name": "Test User", "phone": "9000000001", "preferred_language": "en"})
            record.setdefault("address", {"line1": "10 Main Rd", "city": "Mumbai", "pincode": "400001"})
            record.setdefault("items", [])

            ship = FakeShipment(
                ndr=record,
                status="NDR",
                payment_mode=record["payment_mode"],
                address=dict(record["address"]),
                timeline=[{
                    "at": record["attempted_at"],
                    "event": "DELIVERY_FAILED",
                    "detail": record["reason_code"],
                }],
            )
            self.shipments[awb] = ship
            if awb not in self.ndr_order:
                self.ndr_order.append(awb)
            return record

    def inspect_shipment(self, awb: str) -> FakeShipment | None:
        with self._lock:
            return self.shipments.get(awb)

    def duplicate_bookings(self) -> dict[str, int]:
        with self._lock:
            dups: dict[str, int] = {}
            for awb, s in self.shipments.items():
                if s.reattempt_commits > 1:
                    dups[f"{awb}:reattempt"] = s.reattempt_commits
                if s.address_commits > 1:
                    dups[f"{awb}:address"] = s.address_commits
                if s.payment_commits > 1:
                    dups[f"{awb}:payment"] = s.payment_commits
                if s.rto_commits > 1:
                    dups[f"{awb}:rto"] = s.rto_commits
                if s.opt_out_commits > 1:
                    dups[f"{awb}:opt_out"] = s.opt_out_commits
            return dups

    def audit_summary(self) -> dict[str, Any]:
        dups = self.duplicate_bookings()
        with self._lock:
            return {
                "shipments": len(self.shipments),
                "raw_requests": self.raw_requests,
                "injected_500s": self.injected_500s,
                "injected_429s": self.injected_429s,
                "injected_lost_responses": self.injected_lost_responses,
                "raw_write_calls": self.raw_write_calls,
                "deduped_write_replays": self.deduped_write_replays,
                "missing_idempotency_keys": self.missing_idempotency_keys,
                "duplicate_bookings_count": len(dups),
                "duplicate_bookings": dups,
            }

    def _auth_key(self, authorization: str | None) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing bearer token")
        key = authorization[7:].strip()
        if key not in self.valid_api_keys and self.valid_api_keys:
            raise HTTPException(status_code=401, detail="Invalid API key")
        return key

    def _maybe_fault(self, key: str) -> Response | None:
        with self._lock:
            self.raw_requests += 1
            if self.faults.enforce_rate_limit:
                now = time.monotonic()
                hits = [t for t in self._rate_hits.get(key, []) if now - t < 60.0]
                if len(hits) >= self.faults.rate_limit_per_min:
                    self._rate_hits[key] = hits
                    self.injected_429s += 1
                    retry_after = max(0.05, 60.0 - (now - hits[0]))
                    return JSONResponse(
                        status_code=429,
                        content={"error": "rate_limited"},
                        headers={"Retry-After": f"{retry_after:.2f}"},
                    )
                hits.append(now)
                self._rate_hits[key] = hits

            if self.faults.fail_429_rate > 0 and self._rng.random() < self.faults.fail_429_rate:
                self.injected_429s += 1
                return JSONResponse(
                    status_code=429,
                    content={"error": "injected_429"},
                    headers={"Retry-After": str(self.faults.retry_after_seconds)},
                )
            if self.faults.fail_500_rate > 0 and self._rng.random() < self.faults.fail_500_rate:
                self.injected_500s += 1
                return JSONResponse(status_code=500, content={"error": "injected_500"})
        return None

    def _should_lose_write_response(self, awb: str) -> bool:
        with self._lock:
            if self.faults.lose_first_write_per_awb and awb not in self.lost_once_awbs:
                self.lost_once_awbs.add(awb)
                self.injected_lost_responses += 1
                return True
            if self.faults.lose_write_response_rate > 0 and self._rng.random() < self.faults.lose_write_response_rate:
                self.injected_lost_responses += 1
                return True
        return False

    def _execute_write(
        self,
        key: str,
        awb: str,
        action: str,
        idem_key: str | None,
        mutator,
    ) -> Response:
        with self._lock:
            self.raw_write_calls += 1
            if not idem_key:
                self.missing_idempotency_keys += 1
            else:
                store_key = (key, awb, f"{action}:{idem_key}")
                cached = self.idempotency_store.get(store_key)
                if cached is not None:
                    self.deduped_write_replays += 1
                    return JSONResponse(status_code=cached[0], content=cached[1])

            ship = self.shipments.get(awb)
            if ship is None:
                return JSONResponse(status_code=404, content={"error": "Shipment not found"})

            status_code, body = mutator(ship)
            if idem_key:
                self.idempotency_store[(key, awb, f"{action}:{idem_key}")] = (status_code, body)

        if self._should_lose_write_response(awb):
            if self.faults.lost_response_mode == "read_timeout":
                raise httpx.ReadTimeout("Simulated lost write response after commit")
            return JSONResponse(status_code=502, content={"error": "lost_response_after_commit"})

        return JSONResponse(status_code=status_code, content=body)

    def make_app(self) -> FastAPI:
        app = FastAPI(title="Fake Dellivery TMS")
        tms = self

        @app.post("/v1/sandbox/tenants")
        async def create_tenant(request: Request):
            body = await request.json()
            name = body.get("name") or "tenant"
            new_key = "fake_" + hashlib.sha256(f"{name}:{uuid.uuid4().hex}".encode()).hexdigest()[:24]
            with tms._lock:
                tms.valid_api_keys.add(new_key)
            return JSONResponse(status_code=201, content={"name": name, "api_key": new_key})

        @app.post("/v1/sandbox/ndr")
        async def create_sandbox_ndr(
            request: Request,
            authorization: str | None = Header(default=None),
        ):
            key = tms._auth_key(authorization)
            fault = tms._maybe_fault(key)
            if fault is not None:
                return fault
            body = await request.json()
            awb = f"DLVF{uuid.uuid4().hex[:8].upper()}"
            ndr = tms.seed_ndr({
                "ndr_id": f"NDRF{uuid.uuid4().hex[:8].upper()}",
                "awb": awb,
                "brand": body.get("brand") or "Wakefit",
                "reason_code": body.get("reason_code") or "CUSTOMER_NOT_REACHABLE",
                "courier_remark": "Sandbox generated NDR",
                "customer": {
                    "name": body.get("customer_name") or "Sandbox Customer",
                    "phone": "9876500001",
                    "preferred_language": body.get("language") or "en",
                },
                "address": {"line1": "108 Civil Lines", "city": "Mumbai", "pincode": "400013"},
            })
            return JSONResponse(status_code=201, content=ndr)

        @app.get("/v1/ndr")
        async def list_ndr(
            authorization: str | None = Header(default=None),
            awb: str | None = Query(default=None),
            status: str | None = Query(default=None),
            page: int = Query(default=1, ge=1),
            per_page: int = Query(default=50, ge=1, le=200),
        ):
            key = tms._auth_key(authorization)
            fault = tms._maybe_fault(key)
            if fault is not None:
                return fault

            with tms._lock:
                if awb is not None:
                    ship = tms.shipments.get(awb)
                    rows = [ship.ndr] if ship else []
                    return {
                        "data": rows,
                        "page": 1,
                        "per_page": 1,
                        "total": len(rows),
                        "next_page": None,
                    }
                rows = [
                    tms.shipments[a].ndr
                    for a in tms.ndr_order
                    if status is None or tms.shipments[a].ndr.get("status") == status
                ]
            total = len(rows)
            start = (page - 1) * per_page
            end = start + per_page
            slice_rows = rows[start:end]
            next_page = page + 1 if end < total else None
            return {
                "data": slice_rows,
                "page": page,
                "per_page": per_page,
                "total": total,
                "next_page": next_page,
            }

        @app.get("/v1/shipments/{awb}")
        async def get_shipment(
            awb: str,
            authorization: str | None = Header(default=None),
        ):
            key = tms._auth_key(authorization)
            fault = tms._maybe_fault(key)
            if fault is not None:
                return fault
            ship = tms.inspect_shipment(awb)
            if ship is None:
                return JSONResponse(status_code=404, content={"error": "Not found"})
            return ship.to_shipment_dict()

        @app.get("/v1/pincodes/{pincode}")
        async def get_pincode(
            pincode: str,
            authorization: str | None = Header(default=None),
        ):
            key = tms._auth_key(authorization)
            fault = tms._maybe_fault(key)
            if fault is not None:
                return fault
            valid_fmt = len(pincode) == 6 and pincode.isdigit() and not pincode.startswith("0")
            serviceable = valid_fmt and pincode not in tms.unserviceable_pincodes
            return {
                "pincode": pincode,
                "serviceable": serviceable,
                "cod_available": serviceable,
            }

        @app.post("/v1/shipments/{awb}/reattempt")
        async def post_reattempt(
            awb: str,
            request: Request,
            authorization: str | None = Header(default=None),
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ):
            key = tms._auth_key(authorization)
            fault = tms._maybe_fault(key)
            if fault is not None:
                return fault
            body = await request.json()

            def mutate(ship: FakeShipment):
                ship.status = "REATTEMPT_SCHEDULED"
                ship.next_attempt = {"date": body.get("date"), "slot": body.get("slot")}
                ship.reattempt_commits += 1
                ship.ndr["status"] = "closed"
                ship.timeline.append({
                    "at": _utc_iso(),
                    "event": "REATTEMPT_SCHEDULED",
                    "detail": f"{body.get('date')} {body.get('slot')}: {body.get('note', '')}",
                })
                return 200, ship.to_shipment_dict()

            return tms._execute_write(key, awb, "reattempt", idempotency_key, mutate)

        @app.post("/v1/shipments/{awb}/address")
        async def post_address(
            awb: str,
            request: Request,
            authorization: str | None = Header(default=None),
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ):
            key = tms._auth_key(authorization)
            fault = tms._maybe_fault(key)
            if fault is not None:
                return fault
            body = await request.json()
            pincode = str(body.get("pincode") or "")
            if len(pincode) != 6 or not pincode.isdigit() or pincode in tms.unserviceable_pincodes:
                return JSONResponse(status_code=422, content={"error": "unserviceable_pincode"})

            def mutate(ship: FakeShipment):
                ship.address = {
                    "line1": body.get("line1"),
                    "landmark": body.get("landmark"),
                    "city": body.get("city") or ship.address.get("city"),
                    "pincode": pincode,
                }
                ship.address_commits += 1
                ship.status = "ADDRESS_UPDATED"
                ship.ndr["status"] = "closed"
                ship.timeline.append({
                    "at": _utc_iso(),
                    "event": "ADDRESS_UPDATED",
                    "detail": f"{pincode}",
                })
                return 200, ship.to_shipment_dict()

            return tms._execute_write(key, awb, "address", idempotency_key, mutate)

        @app.post("/v1/shipments/{awb}/payment-mode")
        async def post_payment_mode(
            awb: str,
            request: Request,
            authorization: str | None = Header(default=None),
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ):
            key = tms._auth_key(authorization)
            fault = tms._maybe_fault(key)
            if fault is not None:
                return fault
            body = await request.json()

            def mutate(ship: FakeShipment):
                mode = str(body.get("mode") or "prepaid").upper()
                ship.payment_mode = mode
                if mode == "PREPAID":
                    ship.payment_link = f"https://pay.dellivery.example/{ship.ndr['awb']}"
                ship.payment_commits += 1
                ship.status = "PREPAID_LINK_SENT"
                ship.ndr["status"] = "closed"
                ship.timeline.append({
                    "at": _utc_iso(),
                    "event": "PAYMENT_MODE_CHANGED",
                    "detail": mode,
                })
                return 200, ship.to_shipment_dict()

            return tms._execute_write(key, awb, "payment_mode", idempotency_key, mutate)

        @app.post("/v1/shipments/{awb}/rto")
        async def post_rto(
            awb: str,
            request: Request,
            authorization: str | None = Header(default=None),
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ):
            key = tms._auth_key(authorization)
            fault = tms._maybe_fault(key)
            if fault is not None:
                return fault
            body = await request.json()

            def mutate(ship: FakeShipment):
                ship.status = "RTO"
                ship.rto_commits += 1
                ship.ndr["status"] = "closed"
                ship.timeline.append({
                    "at": _utc_iso(),
                    "event": "RTO_CONFIRMED",
                    "detail": body.get("reason") or "customer_refused",
                })
                return 200, ship.to_shipment_dict()

            return tms._execute_write(key, awb, "rto", idempotency_key, mutate)

        @app.post("/v1/shipments/{awb}/opt-out")
        async def post_opt_out(
            awb: str,
            authorization: str | None = Header(default=None),
            idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
        ):
            key = tms._auth_key(authorization)
            fault = tms._maybe_fault(key)
            if fault is not None:
                return fault

            def mutate(ship: FakeShipment):
                ship.opted_out = True
                ship.opt_out_commits += 1
                ship.ndr["status"] = "closed"
                ship.timeline.append({
                    "at": _utc_iso(),
                    "event": "OPTED_OUT",
                    "detail": "Customer opted out",
                })
                return 200, ship.to_shipment_dict()

            return tms._execute_write(key, awb, "opt_out", idempotency_key, mutate)

        @app.post("/v1/webhooks")
        async def register_webhook(
            request: Request,
            authorization: str | None = Header(default=None),
        ):
            key = tms._auth_key(authorization)
            fault = tms._maybe_fault(key)
            if fault is not None:
                return fault
            body = await request.json()
            url = str(body.get("url") or "")
            with tms._lock:
                tms.webhooks.append(url)
            return JSONResponse(status_code=201, content={"url": url, "status": "registered"})

        return app

    def make_transport(self) -> httpx.ASGITransport:
        return httpx.ASGITransport(app=self.make_app())
