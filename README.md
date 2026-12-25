# Dellivery NDR Rescue

**Live Deployment:** https://dellivery-ndr-rescue-iuej.onrender.com/ (Landing: `/` · Chat: `/chat` · Ops: `/ops` · Health: `/health`)

AI agent that reaches customers after a failed COD delivery attempt, resolves the issue on chat in **English, Hinglish, Hindi (Devanagari), or Tamil (Tamil script)**, and writes the confirmed outcome back to the Dellivery TMS **idempotently** without double-booking.

## FDE Field Notes: What Broke in the Real Sandbox (and How We Fixed It)
| Discovery | Evidence | Engineering Fix |
|---|---|---|
| 2nd `POST /reattempt` can double-book | A different `Idempotency-Key` appended a 2nd `REATTEMPT_SCHEDULED` timeline entry on live sandbox | Persist `Idempotency-Key` before POST; hand all post-booking reschedule changes to ops |
| Prepaid returns `PREPAID_PENDING` | Live `POST /payment-mode` did not return exact string `"PREPAID"` | Verify `"PREPAID" in payment_mode.upper()` on ambiguous write recovery |
| Zero `"hinglish"` labels in feed | All 2,000 events in `eval/ndr_events.jsonl` use only `null`, `en`, `hi`, `ta` | Always detect language from customer text script & cues first, overriding metadata |
| `31%` RTO vs `18%` fail ambiguity | Client brief mixes first-attempt fail rate with pilot brand RTO rate | Documented denominator question in `docs/discovery.md` for Week-1 Ops alignment |
| `gemini-2.5-flash` deprecation | Retired model IDs risk 404/routing drift | Switched default to `gemini-3.5-flash-lite`, verified live with `x-goog-api-key` |

## Architecture

```mermaid
flowchart LR
    TMS["Dellivery TMS API<br/>(30 rpm, 5xx, 429, lost write resp)"]
    WH["POST /webhooks/tms<br/>(optional HMAC)"]
    POLL["Background Poller<br/>(LOW priority, 50/page)"]
    REM["Reminder Sweep<br/>(1x reminder -> ops handoff)"]
    EVAL["POST /api/eval/conversations<br/>POST /api/eval/conversations/{id}/messages"]
    CHAT["Customer Web Chat (/chat)"]
    OPS["Ops Console (/ops)"]
    ORCH["Orchestrator<br/>(1 lock/conv, confirm-before-write)"]
    PII["PII Masker + Log Filter<br/>(local-only address parse)"]
    RULES["Rules Engine<br/>(EN/Hinglish/HI/TA)"]
    LLM["Gemini Classifier<br/>(strict JSON, unclear only)"]
    TPL["Multilingual Templates<br/>+ Brand Config + No-Promise Guard"]
    DB[("SQLite<br/>Shipments · Conversations · WriteAttempts<br/>OptedOutPhones · Timeline · LLMUsage")]

    TMS -->|"ndr.created"| WH
    POLL -->|"GET /v1/ndr"| TMS
    WH --> ORCH
    POLL --> ORCH
    REM --> ORCH
    EVAL --> ORCH
    CHAT --> ORCH
    OPS <--> DB
    OPS -->|"takeover / reply"| ORCH
    ORCH --> PII --> RULES
    RULES -->|"unclear non-address only"| LLM
    ORCH --> TPL
    ORCH <--> DB
    ORCH -->|"HIGH priority + Idempotency-Key"| TMS
```

## Key Safety & Reliability Guarantees
- **Idempotent writes**: Every mutating TMS write persists a `WriteAttempt` row with `sha256(tenant_id:ndr_id:action:canonical_json)` **before** sending. Retries after `5xx`/timeouts/lost responses reuse the exact same `Idempotency-Key`. If a write remains ambiguous after retries, the agent verifies via `GET /v1/shipments/{awb}` before claiming success (otherwise hands off to ops).
- **Double-reattempt sandbox finding**: Live sandbox testing confirmed a second `POST /v1/shipments/{awb}/reattempt` with a *different* `Idempotency-Key` appends a second `REATTEMPT_SCHEDULED` entry to the shipment timeline. Post-booking reschedule changes are therefore handed to ops instead of risking double-booking.
- **30 req/min per-key priority limiter**: Sliding-window limiter isolated per API key hash. Customer writes/pincode checks (`HIGH`) strictly preempt background NDR polling (`LOW`). Honours `429` + `Retry-After` (seconds and HTTP-date).
- **PII masking & local address parsing**: Name, phone, address, and pincode are masked before any Gemini call and scrubbed globally by `PIILogFilter`. Addresses are parsed 100% locally and never sent to the LLM.
- **Opt-out vs abuse**: `STOP` (and paraphrased opt-out requests across EN/HI/Hinglish/TA) calls `/opt-out` immediately, stores the SHA-256 hashed phone for cross-shipment suppression, confirms once, and silences all future replies/reminders. Insults containing `"stop"` (e.g., `"stop wasting my time"`) close politely with ops contact and perform **no** TMS write.
- **No false promises**: Outbound guardrail rejects promises of refunds, discounts, cashback, or free delivery across agent templates and manual ops replies.
- **Per-brand config**: [`config/brands.json`](config/brands.json) configures `tone` (`friendly` | `formal` | `concise`), `allowed_actions`, and `languages` per brand; editable via `PUT /api/ops/brands/{brand}`.

## Documentation & Links
- **Architecture, data model & trade-offs:** [`ARCHITECTURE.md`](ARCHITECTURE.md)
- **Discovery note (max 2 pages):** [`docs/discovery.md`](docs/discovery.md)
- **Environment template:** [`.env.example`](.env.example)

## Feature Status
| Feature | Status | Notes |
|---|---|---|
| NDR intake (polling 50/page + HMAC webhook, deduped by `ndr_id`) | **Implemented** | Background loop gated by `ENABLE_BACKGROUND_WORKERS=1` |
| Hardened TMS client (30 rpm per-key priority limiter, backoff, `Retry-After`) | **Implemented** | Verified under injected `500`s, `429`s, and lost write responses |
| Idempotent writes + crash/restart recovery (`pending write` retry) | **Implemented** | Persisted `Idempotency-Key` before POST; `GET /shipments/{awb}` verification |
| All 5 reason codes in EN, Hinglish, Hindi script, Tamil script | **Implemented** | Tested on 300 samples + 48 hard cases + live TMS sandbox |
| Local-only address parser + pincode serviceability check (bonus) | **Implemented** | Rejects 5-digit typos and unserviceable 6-digit pincodes before confirm |
| Safety (PII masking, `PIILogFilter`, cross-shipment `STOP`, abuse, no-promise) | **Implemented** | `"stop wasting my time"` closes politely (no write, not opt-out) |
| Gemini fallback (`gemini-3.5-flash-lite`, strict JSON, cost tracking) | **Implemented** | Live API probe verified; degrades safely to ask-to-repeat on timeout |
| Customer web chat (`/chat`) & Ops console (`/ops`, Basic Auth) | **Implemented** | Filters, decision trace, human takeover, metrics, `pending write` badge |
| Per-brand config (`config/brands.json` + `GET/PUT /api/ops/brands`) | **Implemented** | Tone (`friendly`/`formal`/`concise`), allowed actions, languages |
| Exact eval hooks (`/api/eval/conversations`, `/.../messages`) | **Implemented** | Mounted **only** when `ENABLE_EVAL_HOOKS=1`; 24s deadline |
| Outbound voice call for non-responders (bonus) | **Not built** | Deferred to Phase 2 (telephony, TRAI DND, ASR/TTS QA) |

## Test Logins & Access
- **Customer Web Chat (`/chat`) & Eval Hooks (`/api/eval/*`)**: Open (no login required).
- **Ops Console (`/ops` & `/api/ops/*`)**: Protected by HTTP Basic Auth configured via `OPS_CONSOLE_PASSWORD`.
  - **Username:** any non-empty value (e.g., `ops`).
  - **Password:** the value of `OPS_CONSOLE_PASSWORD` set in the deployment environment *(shared separately in submission notes — never committed to this public repo)*.
  - **Local `.env.example` default:** `change_me_for_ops`.

## AI Usage Log
- **Development assistant**: Used Antigravity (Google DeepMind) with Gemini models to plan the 5-gate build, draft FastAPI/SQLAlchemy/HTML/JS modules, build `tests/fake_tms.py` and `eval/hard_cases.jsonl`, run automated checks, and audit docs/security.
- **Human review & verification**: All requirements (`AGENTS.md`, `docs/assignment.md`, `docs/tms_api.md`), final TMS sandbox checks, model deprecation catch (`gemini-2.5-flash` → `gemini-3.5-flash-lite`), hosting trade-offs, and deployment configuration were reviewed and approved gate by gate.
- **Runtime AI usage**: `gemini-3.5-flash-lite` is called **only** for unclear non-address customer messages, returning strict JSON (`intent`, `day_offset`, `slot`, `language`, `confidence`). Code owns all decisions, state transitions, TMS writes, and template replies.

## Quickstart

### 1. Install & configure
```powershell
pip install -r requirements.txt
Copy-Item .env.example .env
# Fill in TMS_BASE_URL, TMS_API_KEY, LLM_API_KEY (LLM_PROVIDER=gemini),
# OPS_CONSOLE_PASSWORD, and ENABLE_EVAL_HOOKS=1
```

### 2. Run the server
```powershell
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```
- Ops Console (HTTP Basic Auth — any username, password = `OPS_CONSOLE_PASSWORD`): `http://127.0.0.1:8000/ops`
- Customer Web Chat (open): `http://127.0.0.1:8000/chat`
- Health Check (open): `http://127.0.0.1:8000/health` (also `/healthz`)

### 3. Run tests & eval harness
```powershell
python -m pytest -v
python eval/run.py --dataset eval/sample_conversations.jsonl --faults all --save eval/sample_report.json
python eval/run.py --dataset eval/hard_cases.jsonl --faults all --save eval/hard_report.json
```

### 4. Lost-response idempotency demo flag
Set `DEMO_DROP_ONE_WRITE_RESPONSE=1` to deliberately drop the response to the **first** successful TMS write once (after sending it). `TMSClient` retries with the identical `Idempotency-Key` and produces **exactly one booking** (verified by `tests/test_brands_and_demo.py`).

## Test Hooks Contract (enabled by `ENABLE_EVAL_HOOKS=1`)
- `POST /api/eval/conversations` `{"awb","tms_api_key"}` → `{"conversation_id","messages":[{"text"}]}` (uses the passed key and fetches one NDR via `?awb=`, never all pages).
- `POST /api/eval/conversations/{id}/messages` `{"text"}` → `{"messages":[{"text"}]}` (returns only after all actions including TMS write-back finish).

## Environment Variables
| Variable | Default | Purpose |
|---|---|---|
| `TMS_BASE_URL` | `https://d2fx6o52qv8n2b.cloudfront.net` | TMS API base URL |
| `TMS_API_KEY` | `""` | Default Bearer key for polling/demo |
| `LLM_PROVIDER` | `gemini` | LLM classifier provider |
| `LLM_API_KEY` | `""` | Gemini API key (optional; rules still handle clear replies) |
| `LLM_MODEL` | `gemini-3.5-flash-lite` | Gemini model ID |
| `ENABLE_EVAL_HOOKS` | `0` | Set `1` to mount `/api/eval/*` (absent when `0`) |
| `ENABLE_BACKGROUND_WORKERS` | `0` | Set `1` to run polling + reminder + pending-write retry loop |
| `OPS_CONSOLE_PASSWORD` | `""` | Password for HTTP Basic Auth on `/ops` & `/api/ops/*` |
| `EVAL_MESSAGE_DEADLINE_SECONDS` | `24.0` | Max seconds before `/api/eval/.../messages` hands off safely |
| `DATABASE_URL` | `sqlite:///./data/ndr_rescue.db` | SQLite database URL (Docker volume: `/app/data`) |
| `POLL_INTERVAL_SECONDS` | `30` | Background polling interval |
| `REMINDER_AFTER_SECONDS` | `1800` | Silence before sending 1 reminder |
| `OPS_HANDOFF_AFTER_SECONDS` | `3600` | Silence after reminder before ops handoff |
| `WEBHOOK_SECRET` | `""` | Optional HMAC-SHA256 secret for `X-Signature` |
| `DEMO_DROP_ONE_WRITE_RESPONSE` | `0` | Set `1` to drop 1st write response once |

## Verified Eval Results (Final TMS State, `--faults all`)
Executed against [`tests/fake_tms.py`](tests/fake_tms.py) with injected `500`s, `429`s, and dropped write responses on the first write per AWB:

| Dataset | Overall | `en` | `hinglish` | `hi` | `ta` | Faults Injected | Duplicates | Missing Keys | LLM Cost / Rescue |
|---|---|---|---|---|---|---|---|---|---|
| `eval/sample_conversations.jsonl` (300) | **300/300 (100.0%)** | 94/94 | 88/88 | 69/69 | 49/49 | `500s=132`, `429s=97`, `lost=224`, `deduped=224` | **0** | **0** | ₹0.0000 (rules handled all 300) |
| `eval/hard_cases.jsonl` (48) | **48/48 (100.0%)** | 30/30 | 10/10 | 4/4 | 4/4 | `500s=18`, `429s=15`, `lost=25`, `deduped=25` | **0** | **0** | ₹0.0000 (rules handled all 48) |

Saved outputs: [`eval/sample_report.json`](eval/sample_report.json), [`eval/hard_report.json`](eval/hard_report.json).

## Deployment Steps (Docker / Render)
> **Warning — Free-tier sleep / cold start:** Render's Free Web Service sleeps after 15 minutes of inactivity. A cold start can take 30–60 seconds and cause automated hidden grading tests (or the 25s eval timeout) to fail. Use a paid **Starter** (always-on) instance with a persistent disk mounted at `/app/data`, or keep it warm before grading.

1. Push to a public GitHub repo (`.env` is gitignored): `git remote add origin <REPO_URL>` then `git push -u origin main`.
2. On Render → **New +** → **Web Service** → connect repo → Runtime: **Docker** → Health Check Path: `/health`.
3. Attach a Persistent Disk mounted at `/app/data` (so SQLite survives restarts and redeploys).
4. Set env vars: `TMS_BASE_URL`, `TMS_API_KEY`, `LLM_PROVIDER=gemini`, `LLM_API_KEY`, `OPS_CONSOLE_PASSWORD`, `ENABLE_EVAL_HOOKS=1`, `ENABLE_BACKGROUND_WORKERS=0` (or `1` if polling live), `DATABASE_URL=sqlite:///./data/ndr_rescue.db`.
5. Verify `GET https://<your-app>.onrender.com/health` → `{"status":"ok"}`.
6. Verify `/ops` prompts for Basic Auth (`401` without password) while `/chat` and `/api/eval/*` stay open.

## Bonus Features Working Live
- **Pincode serviceability check**: `GET /v1/pincodes/{pincode}` runs before confirming any address update (5-digit typos and unserviceable 6-digit pincodes are rejected).
- **Hindi (Devanagari) & Tamil (Tamil script) replies**: Verified live against the TMS sandbox.
- *Not built:* Outbound voice calls for non-responders (deferred to Phase 2).

## Known Failures, Limitations & Honest Gaps
- **Outbound voice calls (bonus)**: Not implemented; documented as Phase 2 in [`docs/discovery.md`](docs/discovery.md).
- **Eval API key persistence**: Eval `tms_api_key` values passed to `/api/eval/conversations` are kept only in memory (never written to SQLite), so a process restart mid-conversation would require re-starting that eval conversation.
- **SQLite single-service pilot**: Fine for pilot & eval; migrate to Postgres before scaling to 2,000 concurrent brands.
- **Local `docker build`**: Not executed in this environment (`docker` is not installed on `PATH`).
- **Interactive Chrome browser QA**: Browser subagent could not connect (Chrome remote debugging disabled); `/ops` and `/chat` were verified via `pytest` and live HTTP smoke checks.
- **Live Gemini `--use-llm` eval**: Not executed across the full 348-case batch (rules handled all 348 cases at ₹0.00/rescue). A live `gemini-3.5-flash-lite` JSON classification probe passed (`intent='prepaid'`, `confidence=0.95`), and error/timeout fallback is verified via mocks in `pytest`.
- **Live public URL**: Deployed and verified at `https://dellivery-ndr-rescue-iuej.onrender.com/` (all 5 reason codes across EN/Hinglish/HI/TA, invalid pincode rejection, `PREPAID_PENDING`, `RTO_CONFIRMED`, abuse/discount/Sunday 0-write checks, `STOP` cross-shipment suppression, and `/ops` `401` Basic Auth passed live). Note: Render Free has no persistent disk and sleeps after 15 min without a keep-awake ping.
