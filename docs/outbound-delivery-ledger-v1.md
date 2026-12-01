# Outbound delivery ledger v1 — design contract

Status: design only; not implemented or deployed. This document covers customer-assistant replies and MultiVocale summary delivery. It does not authorize schema changes, migrations, production writes, secret changes, merge, or live WhatsApp sends.

## Goal and guarantees

Separate computation/business outcome from the external WhatsApp side effect. Persist one logical outbound intent for a source event and reply revision; persist provider acceptance separately from recipient delivery. Avoid claiming exactly-once delivery: Meta send and our database cannot share a transaction, and a client timeout can occur after Meta accepted the message.

Required safety rule: **never automatically resend an intent in `sending` or `outcome_unknown` unless a reconciliation result proves the prior attempt was not accepted.** A provider 2xx without a valid `wamid.` is unknown, not accepted.

## Logical identity and uniqueness

Use a deterministic unique key over:
- tenant/business ID;
- channel (WhatsApp);
- source event ID (inbound WhatsApp message ID or stable API event ID);
- delivery purpose (assistant reply or MultiVocale batch summary);
- reply/batch revision.

Enforce uniqueness in durable storage, not only in process memory or Redis TTL markers. Replaying the same source event returns the existing intent and its current delivery state. A deliberate revised response must use a new revision and be auditable.

Store a canonical request fingerprint and minimal metadata. Avoid storing phone numbers or full message content in logs. Prefer a protected payload reference or encrypted payload at rest; define retention and deletion together with the data owner before implementation.

## State model

- `queued`: durable intent exists; no provider call has started.
- `sending`: a worker owns a short lease and is about to call Meta; attempt record is durable before the call.
- `accepted_by_provider`: Meta returned a valid `wamid.`; this is not delivery confirmation.
- `delivered`: a verified Meta status callback reports delivered.
- `read`: optional terminal/advanced status if read receipts are in scope.
- `failed_definitive`: provider definitively rejected before acceptance; controlled retry may be offered.
- `outcome_unknown`: transport timeout, connection loss, 5xx, malformed 2xx, worker crash after attempt start, or any result that cannot prove acceptance/rejection.
- `failed_permanent`: policy/recipient/content error that requires correction, not automatic retry.

Transitions:
- queued → sending (atomic claim + attempt record + lease/fencing token)
- sending → accepted_by_provider (valid provider message ID)
- sending → failed_definitive (definitive 4xx other than timeout-like 408; classify provider codes carefully)
- sending → outcome_unknown (timeout, 408, 5xx, malformed/ambiguous response, process recovery of stale sending)
- accepted_by_provider → delivered/read (verified callback; idempotent and monotonic)
- failed_definitive → queued only through explicit bounded retry, creating a new attempt while preserving history
- outcome_unknown → accepted/delivered only through verified callback/reconciliation; otherwise manual resolution with operator identity, reason, timestamp, and evidence.

Do not transition an unknown attempt back to queued simply because a lease expired.

## Worker and concurrency contract

1. Create or get the unique intent in the same durable transaction as the committed business outcome where possible.
2. Claim with compare-and-set/row lock and a fencing token; only the current token may finalize the attempt.
3. Persist `sending` and attempt metadata before crossing the Meta side-effect boundary.
4. Call Meta outside the database transaction.
5. Persist the typed result and provider message ID, if any.
6. On crash/restart, stale `sending` becomes `outcome_unknown`; never resend automatically.
7. For confirmed definitive rejection, expose a controlled manual retry with bounded attempts/backoff and a new attempt ID.
8. Callback processing is idempotent; late callbacks may advance an unknown/accepted state but must not overwrite a newer contradictory terminal state without reconciliation.

Redis locks/leases may coordinate workers, but Redis without durable persistence is not the ledger of record.

## Meta callback validation and reconciliation

- Validate `X-Hub-Signature-256` against the exact raw request body using the configured Meta App Secret; fail closed if absent/invalid.
- Parse status updates only after signature validation.
- Match callback `wamid` to the stored provider message ID; validate expected business/phone-number binding.
- Deduplicate callback deliveries and apply monotonic status transitions.
- Record only safe provider status/error codes and timestamps; redact tokens, phone numbers, and message bodies.
- A callback proves the provider's reported status; absence of a callback does not prove non-delivery.
- If no reliable provider lookup is available for an unknown attempt, require operator resolution rather than blind retry.

## Separate computation from delivery

For MultiVocale, keep the computed summary and batch processing result reusable and separate from delivery state. A delivery retry must not re-download/re-transcribe/re-summarize audio. For the customer assistant, do not report a task/action as created unless its business transaction has a persisted verified outcome.

## Required tests before implementation/release

- Duplicate webhook/event before and after prior dedup TTL → one logical intent.
- Concurrent workers → one claim/send attempt at a time; stale fencing token cannot finalize.
- Meta accepts but response is lost → unknown; no blind resend; callback later reconciles.
- Definitive 4xx → controlled manual retry only; same content/revision, new attempt.
- 408, timeout, 5xx, malformed 2xx/no `wamid.` → unknown.
- Crash before provider call, during call, after acceptance, and before state persistence.
- Duplicate/out-of-order callbacks → idempotent monotonic state.
- Restart with persistent store → recover intent and attempts; no duplicate send.
- Logs and telemetry contain no secrets, full phone numbers, or raw customer content.
- Full isolated staging E2E for Meta webhook → bot → API → durable store → callback before release.

## Implementation gates

1. Approve the data model, retention, payload storage/encryption, and ownership.
2. Choose an already-authorized durable store and confirm its cost/availability; do not assume Redis persistence.
3. Build repository-level store interface and deterministic contract tests.
4. Implement storage in an isolated test database only after explicit authorization for the required schema/function changes.
5. Verify callback signature path and provider configuration in staging.
6. Run crash/restart and concurrency tests, then authorized staging E2E.
7. Keep PRs Draft until all gates pass; no production deployment based on CI alone.
