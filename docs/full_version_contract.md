# Full Version Interface Contract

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
| `GatewayAcceptance` | Gateway | Acceptance ID, intent ID, mandate ID, provider ID, reserved amount, issue time |
| `ServiceReceipt` | Provider | Receipt ID, intent ID, provider ID, delivery status, charged amount, result hash, completion time |
| `SettlementBatch` | Gateway | Batch ID, mandate/session, provider, payee, ordered intent IDs, total, records digest |

`verify_quote_binding()` checks quote signature, expiry, trusted payee, and
equality of quote ID, endpoint, payee, amount, and parameter hash with the
Agent-signed intent. Provider execution accepts a valid Gateway acceptance and
is idempotent by intent ID. A terminal receipt is immutable for that intent.

## Payment and Batch Rules

The state machine is `Reserved -> DeliveryUncertain -> Payable -> Batched ->
Submitted -> Settled`, with `Reserved` or `DeliveryUncertain` also able to move
to `Cancelled`. A timeout never releases funds. Expiry and revocation stop new
admissions but do not invalidate previously admitted obligations.

Each full-version batch contains one mandate/session, one provider, and one
payee. `create_batch(..., provider_id=...)` is the strict full-version path and
rejects mixed payees. The omitted `provider_id` path remains for interim
compatibility while existing callers are migrated.

The records digest is SHA-256 over canonical JSON containing the ordered
payment IDs, payee, amount, and verified service receipt hash for each item.
The same immutable `batch_id` is used for every retry. The contract prevents
replay by `(session_id, batch_id)`.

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

- `DeliveryUncertain`: query the provider by intent ID. A valid delivered receipt
  moves to `Payable`; a valid terminal failure moves to `Cancelled`; unavailable
  status leaves the record unresolved and holds its amount.
- `Batched`: query the chain before resubmitting the same batch ID.
- `Submitted`: query the chain and recover the emitted receipt before changing
  local state. Never infer failure solely from a missing local response.
- Every recovery pass is idempotent and emits a reconciliation result.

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

The models for quotes, acceptances, receipts, and batches are present. Quote,
acceptance, and receipt binding validation, the independent outstanding cap,
and provider-payee batch validation are implemented and tested. The next
integration work is persisting the signed records, enforcing quote and
acceptance checks in the admission/provider call path, and moving all
settlement callers to the strict provider batch API.
