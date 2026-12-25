# Dellivery NDR Rescue

Agent that reaches customers after a failed COD delivery, fixes the problem on chat, and writes the result back to the TMS.

## Stack
Python 3.11+, FastAPI, httpx, SQLite (SQLAlchemy), pytest. Plain HTML + JS for console and customer chat. One service.

## Source of truth
docs/assignment.md, docs/tms_api.md, docs/client_brief.md, docs/kickoff_transcript.md. Do not invent endpoints or fields.

## Understanding vs deciding
- The LLM interprets free text and returns strict JSON (intent, date, slot, confidence). Validate it.
- Code decides every action and sends template replies in the customer's language (English, Hinglish, Hindi script, Tamil script).
- Rules handle STOP, plain yes/no, pincodes and date arithmetic.
- Address text never goes to the LLM: parse it locally. Mask name, phone, address and pincode in every prompt and log.
- Low confidence or missing detail: ask one question. Never guess.

## Writes
- Write only what the customer asked for and confirmed. Opt-out needs no confirmation.
- Before sending, save the write and its Idempotency-Key (tenant + NDR id + action + payload). Retries and restarts reuse it.
- After a timeout or 5xx, retry with the same key. If still unclear, check GET /v1/shipments/{awb}. Never tell the customer it is done until verified; otherwise hand to ops.
- One lock per conversation. Dedupe events by ndr_id.
- Test what a second reattempt does in the sandbox. If it can double-book, hand changes to ops.

## Limits
- Bearer auth. 30 requests/minute per key; honour Retry-After; customer actions go before polling.
- Eval requests use the tms_api_key passed in and fetch one NDR with ?awb=, never all pages.

## Behaviour
- Never promise refunds, discounts or free delivery.
- STOP, or a clear request to stop messages: call opt-out, confirm once, send nothing more. Suppress that phone (stored hashed) across all its shipments. "stop wasting my time" is abuse, not opt-out.
- Abuse: close politely, offer ops contact, no write. Off-topic: steer back.
- Refusal: confirm once, then RTO. Don't argue.
- Re-attempts: today to 3 days ahead in Asia/Kolkata, no Sundays; morning, afternoon, evening.
- Check pincode serviceability before writing an address.
- No reply: one reminder, then hand to ops. Human takeover pauses the agent.

## Test hooks (exact; enabled by ENABLE_EVAL_HOOKS=1)
- POST /api/eval/conversations  {"awb","tms_api_key"} -> {"conversation_id","messages":[{"text"}]}
- POST /api/eval/conversations/{id}/messages  {"text"} -> {"messages":[{"text"}]}, only after all actions including TMS write-back finish.

## Working style
Small changes, tests with each feature, never commit secrets.