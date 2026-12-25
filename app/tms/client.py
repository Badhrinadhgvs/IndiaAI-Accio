from __future__ import annotations

import asyncio
import email.utils
import hashlib
import json
import random
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, AsyncIterator

import httpx

from app.config import get_settings, tenant_id_from_key

RETRYABLE_STATUS_CODES = {500, 502, 503, 504}

PRIORITY_HIGH = 0  # customer actions, writes, pincode checks, single-AWB eval reads
PRIORITY_LOW = 1   # background NDR feed polling


def canonical_json(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_idempotency_key(
    tenant_id: str,
    ndr_id: str,
    action: str,
    payload: dict[str, Any],
) -> str:
    raw = f"{tenant_id}:{ndr_id}:{action}:{canonical_json(payload)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    stripped = value.strip()
    try:
        return max(0.0, float(stripped))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(stripped)
        from datetime import datetime, timezone

        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except Exception:
        return None


class _KeyBucket:
    """Sliding-window rate limiter with HIGH-before-LOW priority queues for one API key."""

    def __init__(self, max_per_window: int, window_seconds: float, clock_fn, sleep_fn) -> None:
        self.max_per_window = max_per_window
        self.window_seconds = window_seconds
        self._clock = clock_fn
        self._sleep = sleep_fn
        self._timestamps: deque[float] = deque()
        self._waiters: list[tuple[int, int, asyncio.Event]] = []
        self._seq = 0
        self._cond_lock = asyncio.Lock()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._timestamps and self._timestamps[0] <= cutoff:
            self._timestamps.popleft()

    async def acquire(self, priority: int) -> None:
        async with self._cond_lock:
            self._seq += 1
            ticket = (priority, self._seq)
            event = asyncio.Event()
            self._waiters.append((*ticket, event))
            self._waiters.sort(key=lambda item: (item[0], item[1]))

        try:
            while True:
                wait_for = 0.0
                async with self._cond_lock:
                    now = self._clock()
                    self._prune(now)
                    head = self._waiters[0]
                    if head[2] is event and len(self._timestamps) < self.max_per_window:
                        self._waiters.pop(0)
                        self._timestamps.append(now)
                        # Wake next waiter in case another slot is free
                        if self._waiters and len(self._timestamps) < self.max_per_window:
                            self._waiters[0][2].set()
                        return
                    if len(self._timestamps) >= self.max_per_window:
                        wait_for = max(0.005, (self._timestamps[0] + self.window_seconds) - now)
                    else:
                        event.clear()

                if wait_for > 0:
                    await self._sleep(wait_for)
                else:
                    await event.wait()
        except BaseException:
            async with self._cond_lock:
                self._waiters = [w for w in self._waiters if w[2] is not event]
                if self._waiters:
                    self._waiters[0][2].set()
            raise


class PerKeyPriorityRateLimiter:
    """Shared registry of per-API-key sliding-window priority rate limiters."""

    def __init__(
        self,
        max_per_window: int = 30,
        window_seconds: float = 60.0,
        clock_fn=None,
        sleep_fn=None,
    ) -> None:
        self.max_per_window = max_per_window
        self.window_seconds = window_seconds
        self._clock = clock_fn or time.monotonic
        self._sleep = sleep_fn or asyncio.sleep
        self._buckets: dict[str, _KeyBucket] = {}

    def _bucket_for(self, key_id: str) -> _KeyBucket:
        bucket = self._buckets.get(key_id)
        if bucket is None:
            bucket = _KeyBucket(self.max_per_window, self.window_seconds, self._clock, self._sleep)
            self._buckets[key_id] = bucket
        return bucket

    async def acquire(self, key_id: str, priority: int = PRIORITY_HIGH) -> None:
        if self.max_per_window <= 0:
            return
        await self._bucket_for(key_id).acquire(priority)


# Default process-wide limiter (30 requests / 60s per API key hash)
_default_limiter = PerKeyPriorityRateLimiter(max_per_window=30, window_seconds=60.0)
# Optional Gate 5 demo flag state: drop one write response once after sending
_demo_dropped_once = False


def reset_demo_drop_state() -> None:
    global _demo_dropped_once
    _demo_dropped_once = False


@dataclass
class TMSCallResult:
    ok: bool
    status_code: int | None
    data: Any
    attempts: int
    idempotency_key: str | None = None
    error: str | None = None
    ambiguous: bool = False


class TMSClient:
    """Async client for the Dellivery TMS API.

    Features:
    - Bearer auth (never logs raw API keys)
    - Per-key rolling 30 req/min limiter with HIGH (writes/customer) > LOW (polling) priority
    - Retries with exponential backoff + jitter on 5xx and timeouts/transport errors
    - Honours HTTP 429 + Retry-After (seconds or HTTP-date)
    - Deterministic Idempotency-Key reused verbatim across every retry
    - Paginated NDR listing (next_page until null, with cycle guard)
    """

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        timeout: float = 15.0,
        max_retries: int = 5,
        backoff_base: float = 0.25,
        backoff_cap: float = 6.0,
        transport: httpx.AsyncBaseTransport | None = None,
        rate_limiter: PerKeyPriorityRateLimiter | None = None,
        sleep_fn=None,
        jitter_fn=None,
    ) -> None:
        settings = get_settings()
        self.base_url = (base_url or settings.tms_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.tms_api_key
        self.tenant_id = tenant_id_from_key(self.api_key) if self.api_key else "anon"
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self.transport = transport
        self._rate_limiter = rate_limiter if rate_limiter is not None else _default_limiter
        self._sleep = sleep_fn or asyncio.sleep
        self._jitter = jitter_fn or (lambda: 0.75 + random.random() * 0.5)

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return headers

    def _backoff_delay(self, attempt: int) -> float:
        base = min(self.backoff_cap, self.backoff_base * (2 ** (attempt - 1)))
        return base * self._jitter()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        idempotency_key: str | None = None,
        is_write: bool = False,
        priority: int = PRIORITY_HIGH,
    ) -> TMSCallResult:
        global _demo_dropped_once
        url = f"{self.base_url}{path}"
        headers = self._headers(idempotency_key=idempotency_key)
        last_status: int | None = None
        last_error: str | None = None
        ambiguous = False
        settings = get_settings()

        async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
            for attempt in range(1, self.max_retries + 2):
                await self._rate_limiter.acquire(self.tenant_id, priority=priority)
                try:
                    resp = await client.request(
                        method,
                        url,
                        headers=headers,
                        params=params,
                        json=json_body,
                    )
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_error = f"{type(exc).__name__}"
                    if is_write:
                        ambiguous = True
                    if attempt <= self.max_retries:
                        await self._sleep(self._backoff_delay(attempt))
                        continue
                    return TMSCallResult(
                        ok=False,
                        status_code=last_status,
                        data=None,
                        attempts=attempt,
                        idempotency_key=idempotency_key,
                        error=last_error,
                        ambiguous=ambiguous,
                    )

                last_status = resp.status_code

                # Optional Gate 5 demo flag: drop the first successful write response once
                if (
                    is_write
                    and settings.demo_drop_one_write_response
                    and not _demo_dropped_once
                    and 200 <= resp.status_code < 300
                ):
                    _demo_dropped_once = True
                    last_error = "Simulated lost write response (DEMO_DROP_ONE_WRITE_RESPONSE)"
                    ambiguous = True
                    if attempt <= self.max_retries:
                        await self._sleep(self._backoff_delay(attempt))
                        continue

                if resp.status_code == 429:
                    retry_after = parse_retry_after(resp.headers.get("Retry-After"))
                    last_error = "HTTP 429 rate limited"
                    if attempt <= self.max_retries:
                        await self._sleep(
                            retry_after if retry_after is not None else self._backoff_delay(attempt)
                        )
                        continue
                    return TMSCallResult(
                        ok=False,
                        status_code=429,
                        data=None,
                        attempts=attempt,
                        idempotency_key=idempotency_key,
                        error=last_error,
                        ambiguous=False,
                    )

                if resp.status_code in RETRYABLE_STATUS_CODES:
                    last_error = f"HTTP {resp.status_code}"
                    if is_write:
                        ambiguous = True
                    if attempt <= self.max_retries:
                        await self._sleep(self._backoff_delay(attempt))
                        continue
                    return TMSCallResult(
                        ok=False,
                        status_code=resp.status_code,
                        data=None,
                        attempts=attempt,
                        idempotency_key=idempotency_key,
                        error=last_error,
                        ambiguous=ambiguous,
                    )

                try:
                    data = resp.json() if resp.content else {}
                except ValueError:
                    data = {"raw": resp.text}

                if 200 <= resp.status_code < 300:
                    return TMSCallResult(
                        ok=True,
                        status_code=resp.status_code,
                        data=data,
                        attempts=attempt,
                        idempotency_key=idempotency_key,
                    )

                return TMSCallResult(
                    ok=False,
                    status_code=resp.status_code,
                    data=data,
                    attempts=attempt,
                    idempotency_key=idempotency_key,
                    error=f"HTTP {resp.status_code}",
                    ambiguous=False,
                )

        return TMSCallResult(
            ok=False,
            status_code=last_status,
            data=None,
            attempts=self.max_retries + 1,
            idempotency_key=idempotency_key,
            error=last_error or "Exhausted retries",
            ambiguous=ambiguous,
        )

    async def get_ndr_by_awb(self, awb: str) -> TMSCallResult:
        """Fetch a single NDR using ?awb= (never scans all pages)."""
        res = await self._request("GET", "/v1/ndr", params={"awb": awb}, priority=PRIORITY_HIGH)
        if not res.ok:
            return res
        payload = res.data
        if isinstance(payload, dict) and isinstance(payload.get("data"), list):
            items = payload["data"]
        elif isinstance(payload, list):
            items = payload
        elif isinstance(payload, dict) and payload.get("awb"):
            items = [payload]
        else:
            items = []
        match = next((row for row in items if row.get("awb") == awb), None)
        if match is None and items:
            match = items[0]
        if match is None:
            return TMSCallResult(
                ok=False,
                status_code=404,
                data=None,
                attempts=res.attempts,
                error=f"NDR not found for AWB {awb}",
            )
        return TMSCallResult(ok=True, status_code=res.status_code, data=match, attempts=res.attempts)

    async def iter_ndrs(
        self,
        status: str = "open",
        per_page: int = 50,
        max_pages: int = 200,
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield NDR events across all pages at LOW priority (never blocks writes)."""
        page: int | None = 1
        seen_pages: set[int] = set()
        pages_fetched = 0
        while page is not None and pages_fetched < max_pages:
            if page in seen_pages:
                break
            seen_pages.add(page)
            res = await self._request(
                "GET",
                "/v1/ndr",
                params={"status": status, "page": page, "per_page": per_page},
                priority=PRIORITY_LOW,
            )
            if not res.ok or not isinstance(res.data, dict):
                break
            rows = res.data.get("data") or []
            for row in rows:
                if isinstance(row, dict):
                    yield row
            nxt = res.data.get("next_page")
            page = int(nxt) if isinstance(nxt, int) and nxt > 0 else None
            pages_fetched += 1

    async def list_ndrs(
        self,
        status: str = "open",
        per_page: int = 50,
        max_pages: int = 200,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        async for row in self.iter_ndrs(status=status, per_page=per_page, max_pages=max_pages):
            items.append(row)
        return items

    async def get_shipment(self, awb: str) -> TMSCallResult:
        return await self._request("GET", f"/v1/shipments/{awb}", priority=PRIORITY_HIGH)

    async def check_pincode(self, pincode: str) -> TMSCallResult:
        return await self._request("GET", f"/v1/pincodes/{pincode}", priority=PRIORITY_HIGH)

    async def post_reattempt(
        self,
        awb: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> TMSCallResult:
        return await self._request(
            "POST",
            f"/v1/shipments/{awb}/reattempt",
            json_body=payload,
            idempotency_key=idempotency_key,
            is_write=True,
            priority=PRIORITY_HIGH,
        )

    async def post_address(
        self,
        awb: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> TMSCallResult:
        return await self._request(
            "POST",
            f"/v1/shipments/{awb}/address",
            json_body=payload,
            idempotency_key=idempotency_key,
            is_write=True,
            priority=PRIORITY_HIGH,
        )

    async def post_payment_mode(
        self,
        awb: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> TMSCallResult:
        return await self._request(
            "POST",
            f"/v1/shipments/{awb}/payment-mode",
            json_body=payload,
            idempotency_key=idempotency_key,
            is_write=True,
            priority=PRIORITY_HIGH,
        )

    async def post_rto(
        self,
        awb: str,
        payload: dict[str, Any],
        idempotency_key: str,
    ) -> TMSCallResult:
        return await self._request(
            "POST",
            f"/v1/shipments/{awb}/rto",
            json_body=payload,
            idempotency_key=idempotency_key,
            is_write=True,
            priority=PRIORITY_HIGH,
        )

    async def post_opt_out(
        self,
        awb: str,
        idempotency_key: str,
    ) -> TMSCallResult:
        return await self._request(
            "POST",
            f"/v1/shipments/{awb}/opt-out",
            json_body={},
            idempotency_key=idempotency_key,
            is_write=True,
            priority=PRIORITY_HIGH,
        )

    async def register_webhook(self, url: str) -> TMSCallResult:
        return await self._request(
            "POST",
            "/v1/webhooks",
            json_body={"url": url},
            is_write=False,
            priority=PRIORITY_HIGH,
        )

    async def create_sandbox_ndr(
        self,
        reason_code: str,
        language: str = "en",
        customer_name: str = "Test Customer",
    ) -> TMSCallResult:
        return await self._request(
            "POST",
            "/v1/sandbox/ndr",
            json_body={
                "reason_code": reason_code,
                "language": language,
                "customer_name": customer_name,
            },
            is_write=False,
            priority=PRIORITY_HIGH,
        )
