# Full Version Interface Contract

> M4 implementation note. `v3_创新实施与验收计划.md` remains the milestone plan.

## Version and Compatibility

This contract extends the interim prototype while preserving its existing
`AuthorizationMandate` and `PaymentIntent` fields. New full-version requests
must include `quote_id` and `param_hash`; empty values remain accepted only for
the interim compatibility path.

All monetary values are positive integer minor units. Signed records use the
existing canonical JSON representation and EIP-191 signatures. A verifier must
obtain the expected signer from trusted gateway configuration, never from the
record being verified.

## Records

| Record | Signer | Required binding |
|---|---|---|
| `AuthorizationMandate` | Owner | Mandate, owner, agent, session cap, per-transaction cap, endpoint allowlist, expiry |
| `ServiceQuote` | Provider | Quote ID, provider ID, endpoint, payee, amount, parameter hash, expiry |
| `PaymentIntent` | Agent | Intent ID, mandate ID, endpoint, payee, amount, nonce, idempotency key, quote ID, parameter hash |
| `GatewayAcceptance` | Gateway | Acceptance ID, intent ID, mandate ID, provider ID, reserved amount, digests of the full signed intent and quote, issue time |
| `ServiceReceipt` | Provider | Receipt ID, intent ID, provider ID, the same intent and quote digests, delivery status, charged amount, result hash, completion time |
| `SettlementBatch` | Gateway | Batch ID, mandate/session, provider, payee, ordered intent IDs, total, records digest |

For v3, `register_mandate()` persists a trusted provider ID and signing address
per endpoint, plus the trusted Gateway signing address. The payee can differ
from the Provider signer. `admit_and_reserve(intent, quote=...)` verifies the
Provider signature, expiry and all quote-to-intent fields under the SQLite
write lock. The signed intent and quote are stored in `payment_evidence`.
The Gateway must call `record_acceptance()` before dispatch. The Provider
verifies its signature and recomputes both digests from the records it receives,
executes once per `intent_id`, and
persists its terminal receipt and result in a separate SQLite database.
`get_status(intent_id)` retrieves the same result after response loss/restart.

## Payment and Batch Rules

The state machine is `Reserved -> DeliveryUncertain -> Payable -> Batched ->
Submitted -> Settled`, with `Reserved` or `DeliveryUncertain` also able to move
to `Cancelled`. A timeout never releases funds. Expiry and revocation stop new
admissions but do not invalidate previously admitted obligations.

For v3 payments, `record_verified_receipt()` checks the trusted Provider
signature, identity, signed request digests against the stored intent and quote,
charged amount, terminal status, completion time and
SHA-256 of the returned JSON result. It atomically stores the signed receipt,
result and digest and moves `DELIVERED` to `Payable` or terminal `FAILED` to
`Cancelled`. Identical terminal retries return the current payment; conflicting
terminal records fail. The legacy digest-only `mark_payable()` and direct
`cancel_payment()` reject v3 payments. `DeliveryUncertain` retains budget.

Each full-version batch contains one mandate/session, one provider, and one
payee. `create_batch(..., provider_id=...)` is the strict full-version path and
rejects mixed payees. The omitted `provider_id` path remains for interim
compatibility while existing callers are migrated.

M2 adds `create_settlement_window(mandate_id, window_id, intent_ids)`. Under one
SQLite write lock it reloads and verifies every v3 payable's signed intent,
quote, acceptance, receipt and result hash, then binds all selected payments to
one window. Each child batch remains one Provider/payee pair. The window groups
those children by normalized payee and sends one array call to the unchanged
contract. `window_items` permanently maps each intent to one window and child
batch. Direct child-batch state transitions are rejected.

The window digest is SHA-256 over canonical JSON with version
`v3-payee-netting-1`, `window_id`, `mandate_id`, and items sorted by `intent_id`.
Each item contains `intent_id`, trusted `provider_id`, lowercase payee, amount,
and SHA-256 of the complete signed Provider receipt. Input order cannot change
the digest. `window_groups.event_index` maps each on-chain aggregate event to
all contributing `window_items`. `WindowChainClient` checks the session owner,
Gateway, budget, fixed window ID, transaction sender and calldata, and emitted
events. `recover_window()` passes only its verified receipt to
`mark_window_submitted`; the database validates session, batch ID, payee,
amount and total. A window with a persisted transaction attempt additionally
requires its matching hash to be marked `Confirmed` before submission.
`mark_window_settled` advances all children together. The
contract itself does not validate the window digest or the off-chain mapping.
The contract prevents replay by `(session_id, window_id)` only.

M3 reads a session-wide v3 `Payable` queue and the outstanding amount from one
SQLite snapshot. `payable_at` is persisted at the verified receipt transition;
existing payable rows are backfilled from settlement events during migration.
The LSM-Adaptive policy observes global arrivals, applies liquidity pressure,
hard count/amount limits and the earliest submission deadline before its EWMA
and dynamic fee logic. `run_scheduler_tick()` passes only selected intent IDs
to the M2 window transaction, which revalidates all signed evidence. Decision
snapshots, reasons, targets, selected IDs and window IDs are persisted. The
caller must invoke another tick when a payable arrives, fee conditions change,
or the logged `next_wakeup_at` deadline is reached. `chain_client=` routes
submission through M4's durable transaction path; `submit_window=` remains
for M3 regression compatibility.

## Budget Invariants

```text
committed = Reserved + DeliveryUncertain + Payable + Batched + Submitted + Settled
outstanding = Reserved + DeliveryUncertain + Payable + Batched + Submitted

committed <= session_cap
outstanding <= admission_cap <= session_cap
```

`Settled` continues to consume the session budget but no longer consumes the
outstanding cap. `Cancelled` consumes neither. When omitted at registration,
`admission_cap` defaults to `session_cap` for compatibility; full-version
mandates should set it explicitly.

## Recovery Contract

- `DeliveryUncertain`, or v3 `Reserved` with a persisted Gateway acceptance:
  query the provider by intent ID. A valid delivered receipt
  moves to `Payable`; a valid terminal failure moves to `Cancelled`; unavailable
  status leaves the original state unresolved and holds its amount. A `Reserved`
  payment without an acceptance is not scanned as a dispatched request.
- `Batched`: persist the signed transaction hash, raw bytes, nonce, chain ID,
  contract and Gateway before broadcast. Query the fixed window ID and
  transaction before rebroadcasting the same bytes. A missing transaction is
  unknown; a confirmed revert permits an explicit retry with the same window ID.
- `Submitted`: query the chain and recover the emitted receipt before changing
  local state. Never infer failure solely from a missing local response.
- `recover_all()` scans unresolved records on startup or operator invocation.
  SQLite claims serialize each recovery action and every action is logged.
  No background daemon or external RPC deployment is included.
- Every recovery pass is idempotent. Unknown outcomes retain their admission
  reservation. Only a valid signed terminal `FAILED` Provider receipt releases
  a v3 reservation.

## Reconciliation Invariants

```text
initial_prefund = confirmed_owner_debits + unused_onchain_balance
confirmed_owner_debits = provider_credits = sum(amount where state = Settled)
committed <= session_cap
outstanding <= admission_cap
```

The accounting difference must be zero for completed runs. Unresolved cases are
reported separately and must remain included in outstanding funds.

## Implementation Status

M1 signed evidence and Provider status lookup are implemented. M2 adds
deterministic payee aggregation, persistent window mapping, a ten-purchase EVM
scenario, and local EVM Gas comparison. M3 adds session-wide LSM-Adaptive
decisions, independent ablation switches, decision logs and an integrated
local-EVM scenario. M4 adds restart scanning, durable signed transactions,
chain event verification, six fault injections and concurrent admission-cap
tests. The interim path remains for historical regression. The Py-EVM evidence
reopens Gateway and Provider objects while retaining the same in-process chain;
`WindowChainClient.from_rpc()` provides a persistent-node adapter but is not
an external-node deployment test. A compromised Gateway can use a different
batch ID to debit the same semantic obligation again while still under the
contract session cap; only the SQLite one-window-per-intent rule prevents this
within the trusted Gateway path.
