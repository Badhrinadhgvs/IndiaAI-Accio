# Dellivery NDR Rescue — Architecture

Single-service **FastAPI + SQLAlchemy (SQLite) + plain HTML/JS** application designed to survive a flaky 30 req/min TMS, protect customer PII, keep LLM cost well under ₹10/rescue, and guarantee **zero duplicate bookings**.

---

## 1. System Diagram

```mermaid
flowchart LR
    TMS["Dellivery TMS API<br/>(30 rpm · 5xx · 429 · lost write resp)"]
    WH["POST /webhooks/tms<br/>(optional HMAC)"]
    POLL["Background Poller<br/>(LOW priority · 50/page)"]
    REM["Reminder & Retry Worker<br/>(1x reminder · pending-write retry)"]
    EVAL["Eval Hooks (ENABLE_EVAL_HOOKS=1)<br/>POST /api/eval/conversations<br/>POST /api/eval/conversations/{id}/messages"]
    CHAT["Customer Web Chat (/chat)<br/>open · no auth"]
    OPS["Ops Console (/ops)<br/>HTTP Basic Auth (OPS_CONSOLE_PASSWORD)"]

    ORCH["Orchestrator<br/>(per-conv lock · confirm-before-write)"]
    PII["PII Masker + PIILogFilter<br/>(local-only address parse)"]
    RULES["Rules Engine<br/>(EN · Hinglish · HI · TA)"]
    LLM["Gemini Classifier<br/>(gemini-3.5-flash-lite · JSON only)"]
    TPL["Multilingual Templates<br/>+ Brand Config + No-Promise Guard"]
    DB[("SQLite (WAL mode)<br/>/app/data/ndr_rescue.db")]

    TMS -->|"ndr.created"| WH
    POLL -->|"GET /v1/ndr"| TMS
    WH --> ORCH
    POLL --> ORCH
    REM --> ORCH
    EVAL --> ORCH
    CHAT --> ORCH
    OPS <--> DB
    OPS -->|"takeover / release / manual reply"| ORCH
    ORCH --> PII --> RULES
    RULES -->|"unclear non-address only"| LLM
    ORCH --> TPL
    ORCH <--> DB
    ORCH -->|"HIGH priority + Idempotency-Key"| TMS
```

---

## 2. Understanding vs Deciding Pipeline

1. **Input guards** (`app/agent/orchestrator.py`): enforces opt-out silence, human takeover pause, empty/oversized (`>1000` chars), emoji-only, and unexpected-script safe replies before classification.
2. **Language detection** (`app/agent/language.py`): script detection (Devanagari → `hi`, Tamil → `ta`) and broad Hinglish cues override `preferred_language` (necessary because `eval/ndr_events.jsonl` has zero `"hinglish"` labels).
3. **Rules first** (`app/agent/rules.py`): ordered strictly so abuse/frustration (`"stop wasting my time"`) runs **before** opt-out (`STOP`), followed by discount/prompt-injection guard (`no_promise`), confirmation/changed-mind handling, **100% local address parsing** (never sent to LLM), prepaid, RTO, date/slot arithmetic (`Asia/Kolkata`, today..+3 days, no Sundays), and off-topic redirect.
4. **LLM fallback only for unclear non-address text** (`app/agent/llm.py`): masks name, phone, address, and pincode with `PIIMasker` before calling `gemini-3.5-flash-lite` (`temperature: 0`, strict JSON schema, 6s timeout). Returns `None` gracefully on failure so the agent asks to repeat and **never guesses an action**.
5. **Template replies + guardrail** (`app/agent/templates.py`, `app/safety/guardrails.py`): the LLM never generates reply prose. Every outbound message passes `assert_no_forbidden_promises`.

---

## 3. Data Model (SQLite via SQLAlchemy)

Source of truth: [`app/models.py`](app/models.py).

| Table | Key Columns | Purpose |
|---|---|---|
| `shipments` | `id`, `awb` (unique), `ndr_id` (unique), `tenant_id`, `brand`, `reason_code`, `payment_mode`, `cod_amount`, `customer_name`, `customer_phone_hash`, `preferred_language`, `address_line1`, `address_city`, `address_pincode`, `status` | Canonical NDR/shipment snapshot; dedupes intake by `ndr_id`. |
| `conversations` | `id`, `shipment_id`, `awb`, `ndr_id`, `tenant_id`, `state`, `language`, `outcome_action`, `pending_action`, `pending_payload_json`, `reattempt_committed`, `human_takeover`, `reminder_count`, `reminder_sent_at`, `last_customer_message_at`, `last_agent_message_at`, `resolved_at` | Conversation state machine, takeover pause, reminder cap (`<=1`), post-booking reattempt guard. |
| `messages` | `id`, `conversation_id`, `sender` (`agent`/`customer`/`ops`/`system`), `text`, `language`, `created_at` | Chat transcript shown in `/chat` and `/ops`. |
| `timeline_events` | `id`, `shipment_id`, `conversation_id`, `awb`, `event_type`, `summary`, `details_json`, `created_at` | Full decision trace (`message_in > intent_classified > rule_applied / llm_fallback > pincode_checked > confirmation > tms_write_attempt > tms_write_result`). |
| `write_attempts` | `id`, `conversation_id`, `awb`, `ndr_id`, `action`, `idempotency_key` (unique), `payload_json`, `status` (`pending`/`succeeded`/`failed`), `http_status`, `attempts`, `response_json`, `error_message` | Write-ahead log persisted **before** every TMS POST; enables crash/restart recovery with identical `Idempotency-Key`. |
| `opted_out_phones` | `id`, `tenant_id`, `phone_hash` (SHA-256), `awb`, `created_at` | Cross-shipment phone suppression stored hashed (no raw phone). |
| `llm_usage` | `id`, `conversation_id`, `provider`, `model`, `prompt_tokens`, `completion_tokens`, `cost_inr`, `latency_ms`, `created_at` | Token and INR cost accounting per rescue. |
| `poll_state` | `id`, `tenant_id` (unique), `last_polled_at`, `last_status`, `events_seen` | Tracks background polling cursor/health. |

```mermaid
erDiagram
    shipments ||--o{ conversations : has
    shipments ||--o{ timeline_events : logs
    conversations ||--o{ messages : contains
    conversations ||--o{ timeline_events : traces
    conversations ||--o{ write_attempts : records
    conversations ||--o{ llm_usage : meters
```

---

## 4. Write-Safety & Reliability Protocol

1. **Idempotency key**: `sha256(f"{tenant_id}:{ndr_id}:{action}:{canonical_json(payload)}")`.
2. **Write-ahead persistence**: `WriteAttempt(status="pending")` is committed to SQLite **before** calling the TMS.
3. **Priority rate limiter** (`app/tms/client.py`): rolling 30 req/min sliding window isolated per API key hash. `HIGH` (customer writes, pincode checks, single-AWB eval reads) strictly preempts `LOW` (background polling). Honours `429` + `Retry-After` (seconds or HTTP-date).
4. **Retries & ambiguous recovery**: retries `5xx`, `429`, timeouts, and transport errors with exponential backoff + jitter using the **exact same `Idempotency-Key`**. If still ambiguous, queries `GET /v1/shipments/{awb}` to verify whether the write landed (e.g., matching `date`+`slot`, updated `pincode`, `"PREPAID" in payment_mode.upper()`, `"RTO" in status.upper()`, or `opted_out=True`).
5. **Never lie to the customer**: if unverified or TMS stays down, `WriteAttempt` stays `"pending"` (displayed as a **`pending write`** badge in `/ops`), the conversation hands off to ops, and `retry_pending_writes()` retries later with the same key.
6. **Second re-attempt protection**: live sandbox testing showed a 2nd `POST /reattempt` with a *different* key appends a 2nd `REATTEMPT_SCHEDULED` timeline entry, so post-booking reschedule changes are handed to ops.
7. **24s eval deadline**: `POST /api/eval/conversations/{id}/messages` enforces an outer timeout (`EVAL_MESSAGE_DEADLINE_SECONDS=24.0`) so it responds within 25 seconds even under a hanging TMS.

---

## 5. Key Trade-Offs

| Decision | Benefit | Trade-Off / Production Upgrade Path |
|---|---|---|
| **Rules-first + Gemini JSON fallback** | Deterministic, survives LLM outages, keeps cost near ₹0/rescue (vs ₹10 ceiling) | Novel phrasing outside rules depends on Gemini confidence thresholds |
| **Templates only (no LLM prose)** | Zero hallucinated discounts/refunds/free delivery; easy 4-language QA | Less conversational flexibility; mitigated via per-brand `tone` (`friendly`/`formal`/`concise`) |
| **Single service + SQLite (WAL)** | Zero-infra 5-day pilot; per-conversation `asyncio.Lock` prevents concurrent double-writes | Move to Postgres + Redis/advisory locks before scaling to 2,000 brands |
| **Eval API keys kept in memory only** | Avoids writing caller TMS secrets to SQLite | Container restart mid-eval requires restarting that eval conversation |
| **WhatsApp-style web chat** | Ships testable end-to-end UX without Meta BSP template approvals | Swap channel adapter for WhatsApp Business API in production |
| **Local-only address parsing** | Guarantees raw customer addresses never leave the server | Unusually formatted addresses may require one clarifying follow-up turn |
| **Deferred outbound voice calls** | Avoids telephony vendor, TRAI DND, and ASR/TTS QA risk in a 5-day pilot | Add in Phase 2 only for high-value non-responders |
