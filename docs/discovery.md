# Dellivery NDR Rescue — Discovery Note

**Draft for review** | Pilot: 5-day FDE placement | Sponsor: Ritu Malhotra, Head of Last-Mile Operations

## 1. Problem & Today's Process
Dellivery ships for 2,000 D2C brands. ~18% of COD orders fail on the first delivery attempt (NDR), and every shipment that converts to RTO costs the brand ₹150–200 in two-way freight.

Today, a 40-person NDR desk in Gurugram works off a spreadsheet:
1. Failed attempts land in the TMS NDR feed (polled in pages of 50; webhooks drop events).
2. Agents manually call customers, typically after the courier has already marked the parcel for return.
3. Contact rate is ~35%. Resolved outcomes are re-entered manually into the TMS.
4. No structured guardrails prevent accidental double reschedules, discount promises, or repeated messaging after opt-out.

## 2. Users & Jobs to Be Done
| User | Need |
|---|---|
| **COD Customer** | Reply once in their preferred language (EN, Hinglish, Hindi, Tamil) to pick a slot, fix an address, pay online, cancel, or stop messages. |
| **NDR Desk Agent (Gurugram)** | See every live conversation, jump in cleanly when human judgment is needed (human takeover), and trust the timeline. |
| **Head of Ops (Ritu)** | Cut RTO rates, reach every NDR within 30 minutes, prevent courier double-booking penalties, and keep AI cost below ₹10/rescued shipment. |
| **Brand Partners** | Fewer RTOs, zero unauthorized discounts/refunds/free-delivery promises, and controllable tone/actions per brand. |
| **TMS Engineering (Karan)** | Stay within 30 req/min/key, handle 5xx flakiness cleanly, check pincode serviceability before address writes, and send `Idempotency-Key` on every write. |

## 3. Success Metrics (4-Week Pilot)
| Metric | Baseline | 4-Week Target | How Measured |
|---|---|---|---|
| Contacted within 30 min | ~35% manual | ≥ 90% | `first_outbound_at - attempted_at` |
| Pilot RTO rate | 31%* | < 24% | TMS final shipment status |
| Re-attempt success rate | Unclear | > 70% | Delivered on rescued re-attempt |
| Median time to resolve | Hours / post-RTO | < 2 hours | `resolved_at - created_at` |
| AI cost per rescued shipment | — | < ₹10 (rules-first target < ₹0.50) | Logged Gemini token usage ÷ rescued count |
| Duplicate TMS bookings | Prior vendor incident | 0 | `Idempotency-Key` + `write_attempts` audit |

> *Metric ambiguity to confirm in week 1:* The brief cites both "18% of COD shipments fail on the first attempt" and "RTO rate on pilot brands down from 31% to below 24%." Confirm whether 31% is the share of NDRs converting to RTO, or overall brand RTO across multi-attempt COD orders.

## 4. Pilot Scope vs Non-Scope
**In scope (5-day pilot):**
- NDR intake via polling (50/page) **plus** webhook, deduplicated by `ndr_id`.
- Multilingual WhatsApp-style web chat (EN, Hinglish, Hindi script, Tamil script) with rules-first understanding and Gemini fallback for unclear text only.
- All 5 failure reasons: `CUSTOMER_NOT_REACHABLE`, `ADDRESS_ISSUE` (local parsing + pincode serviceability check), `COD_NOT_READY` (switch to prepaid), `FUTURE_DELIVERY_REQUESTED`, `CUSTOMER_REFUSED`.
- Explicit confirmation before any mutating write; IST window today..+3 days, no Sundays, slots morning/afternoon/evening.
- Idempotent TMS write-back, lost-response recovery, per-shipment decision trace, one reminder then ops handoff.
- Safety: PII masking in LLM prompts and logs, hashed cross-shipment STOP suppression, polite abuse closure, zero refund/discount promises.
- Ops console with filters, live conversation view, human takeover, metrics, and simple per-brand config.

**Out of scope (deferred to Phase 2):**
- Outbound voice calls for non-responders (requires telephony vendor, TRAI DND compliance, ASR/TTS QA).
- Official WhatsApp Business API (BSP) templates & billing (pilot uses a WhatsApp-style web chat).
- Automated refund/discount negotiations or payment gateway hosting (TMS sends the prepaid link).
- Live courier GPS ETA promises or warehouse SLA workflows.
- Multi-region active-active deployment (single service + SQLite for pilot; Postgres before scaling to 2,000 brands).

## 5. Key Risks & Mitigations
| Risk | Impact | Mitigation |
|---|---|---|
| **Lost write response / 5xx retries** | Courier gets duplicate shipment in run (penalty) | Persist `Idempotency-Key` before POST; retry with identical key; verify via `GET /v1/shipments/{awb}` if still unclear; hand to ops if unverified. |
| **Second re-attempt double-books** | Wrong courier dispatch | Test live sandbox behaviour in Gate 1; if a second re-attempt can double-book, route reschedule *changes* to ops. |
| **30 req/min rate limit saturation** | Customer replies delayed by polling | Per-key sliding-window limiter with `HIGH` priority for customer writes/pincode checks over `LOW` background polling; honour `429 Retry-After`. |
| **PII leakage to LLM or logs** | Legal/privacy breach | Mask name, phone, address, pincode before Gemini; parse address text 100% locally; global log scrubbing filter. |
| **False promises / prompt injection** | Brand bills Dellivery (e.g., 10% off incident) | Templates only (LLM never writes reply prose); outbound no-promise guardrail; explicit refusal of discount demands. |
| **Confusing frustration with STOP** | Lost rescue or illegal messaging | Classify abuse (`"stop wasting my time"`) before opt-out; true `STOP` calls `/opt-out`, suppresses hashed phone across shipments, confirms once. |
| **Sunday / invalid pincode writes** | Rejected TMS writes, wasted run | IST date validation excluding Sundays; 6-digit + `GET /v1/pincodes/{pincode}` check before confirmation. |

## 6. Week-1 Rollout Measurement Plan
1. Track funnel by brand, city, language, and reason code: `ingested → contacted → replied → confirmed → verified write → delivered`.
2. Audit 100% of `opted_out`, `closed_abuse`, `handed_to_ops`, and failed/retried writes daily.
3. Sample 50 rescued conversations across EN/Hinglish/HI/TA to measure wrong-reschedule rate and confirm Gemini fallback stays < 25% of turns (keeping cost well under ₹10/rescue).
4. Review baseline vs pilot RTO denominator with Finance and Ops before scaling beyond initial pilot brands.
