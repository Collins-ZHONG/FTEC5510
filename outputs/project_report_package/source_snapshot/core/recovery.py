"""Restart-safe recovery of uncertain deliveries and settlement windows."""

from dataclasses import dataclass
import time
from uuid import uuid4

from contracts.recovery_client import WindowChainClient
from core.ledger_db import LedgerDB
from services.mock_services import SignedMockServiceRegistry


@dataclass(frozen=True)
class RecoveryResult:
    record_key: str
    status: str
    detail: str = ''


def recover_delivery(db: LedgerDB, provider: SignedMockServiceRegistry,
                     intent_id: str, *, now: int | None = None,
                     holder: str | None = None) -> RecoveryResult:
    current = int(time.time()) if now is None else now
    key = f'delivery:{intent_id}'
    owner = holder or str(uuid4())
    if not db.claim_recovery(key, owner, now=current, lease_seconds=300):
        return RecoveryResult(key, 'Claimed')
    try:
        payment = db.get_payment(intent_id)
        if payment['state'] not in {'Reserved', 'DeliveryUncertain'}:
            return RecoveryResult(key, payment['state'])
        terminal = provider.get_status(intent_id)
        if terminal is None:
            result = RecoveryResult(key, payment['state'], 'Provider has no terminal result')
        else:
            receipt, payload = terminal
            updated = db.record_verified_receipt(receipt, payload, now=current)
            result = RecoveryResult(key, updated['state'])
        db.record_recovery_event(key, 'query_provider', result.status,
                                 {'detail': result.detail}, now=current)
        return result
    finally:
        db.release_recovery(key, owner)


def recover_window(db: LedgerDB, chain: WindowChainClient, window_id: str,
                   *, now: int | None = None, holder: str | None = None,
                   retry_failed: bool = False) -> RecoveryResult:
    current = int(time.time()) if now is None else now
    key = f'window:{window_id}'
    owner = holder or str(uuid4())
    if not db.claim_recovery(key, owner, now=current, lease_seconds=300):
        return RecoveryResult(key, 'Claimed')
    try:
        window = db.get_settlement_window(window_id)
        if window['status'] == 'Settled':
            return RecoveryResult(key, 'Settled')
        attempts = db.get_window_attempts(window_id)
        attempt = attempts[-1] if attempts else None
        observation = chain.inspect(window, attempt)
        if observation.status == 'confirmed':
            if attempt is not None:
                db.update_window_attempt(attempt['tx_hash'], 'Confirmed')
            if window['status'] == 'Batched':
                db.mark_window_submitted(window_id, observation.receipt, now=current)
            updated = db.mark_window_settled(window_id, observation.tx_hash, now=current)
            result = RecoveryResult(key, updated['status'], observation.tx_hash or '')
        elif observation.status == 'pending':
            if attempt is not None:
                db.update_window_attempt(attempt['tx_hash'], 'Pending')
            result = RecoveryResult(key, 'Pending', observation.detail)
        elif observation.status == 'failed':
            if attempt is not None:
                db.update_window_attempt(attempt['tx_hash'], 'Failed', error=observation.detail)
            if not retry_failed:
                result = RecoveryResult(key, 'Failed', observation.detail)
            elif not chain.can_pay(window):
                result = RecoveryResult(key, 'Blocked', 'Session budget or owner balance is insufficient')
            else:
                signed = chain.prepare(window)
                attempt = db.record_window_attempt(window_id, signed, now=current)
                try:
                    chain.broadcast(attempt)
                    db.update_window_attempt(attempt['tx_hash'], 'Broadcast')
                except Exception as exc:
                    result = RecoveryResult(key, 'Unknown', str(exc))
                else:
                    return _finish_broadcast(db, chain, window, attempt, key, current)
        elif window['status'] == 'Submitted':
            result = RecoveryResult(key, 'Unknown', 'Submitted window lacks chain confirmation')
        elif attempt is not None and attempt['status'] != 'Failed':
            if attempt['status'] == 'Prepared' or observation.status == 'missing':
                try:
                    chain.broadcast(attempt)
                    db.update_window_attempt(attempt['tx_hash'], 'Broadcast')
                except Exception as exc:
                    # A failed send does not establish that the transaction cannot land.
                    result = RecoveryResult(key, 'Unknown', str(exc))
                else:
                    return _finish_broadcast(db, chain, window, attempt, key, current)
            else:
                result = RecoveryResult(key, 'Unknown', 'Broadcast transaction is not observable')
        elif attempt is not None and not retry_failed:
            result = RecoveryResult(key, 'Failed', 'Explicit retry required')
        elif not chain.can_pay(window):
            result = RecoveryResult(key, 'Blocked', 'Session budget or owner balance is insufficient')
        else:
            signed = chain.prepare(window)
            attempt = db.record_window_attempt(window_id, signed, now=current)
            try:
                chain.broadcast(attempt)
                db.update_window_attempt(attempt['tx_hash'], 'Broadcast')
            except Exception as exc:
                result = RecoveryResult(key, 'Unknown', str(exc))
            else:
                return _finish_broadcast(db, chain, window, attempt, key, current)
        db.record_recovery_event(key, 'inspect_chain', result.status,
                                 {'detail': result.detail}, now=current)
        return result
    finally:
        db.release_recovery(key, owner)


def _finish_broadcast(db: LedgerDB, chain: WindowChainClient, window: dict,
                      attempt: dict, key: str, now: int) -> RecoveryResult:
    observed = chain.inspect(window, attempt)
    if observed.status == 'confirmed':
        db.update_window_attempt(attempt['tx_hash'], 'Confirmed')
        db.mark_window_submitted(window['window_id'], observed.receipt, now=now)
        db.mark_window_settled(window['window_id'], observed.tx_hash, now=now)
        result = RecoveryResult(key, 'Settled', observed.tx_hash or '')
    elif observed.status == 'failed':
        db.update_window_attempt(attempt['tx_hash'], 'Failed', error=observed.detail)
        result = RecoveryResult(key, 'Failed', observed.detail)
    else:
        db.update_window_attempt(attempt['tx_hash'], 'Pending')
        result = RecoveryResult(key, 'Pending', observed.detail)
    db.record_recovery_event(key, 'broadcast', result.status,
                             {'tx_hash': attempt['tx_hash'], 'detail': result.detail}, now=now)
    return result


def recover_all(db: LedgerDB, provider: SignedMockServiceRegistry,
                chain: WindowChainClient, *, now: int | None = None,
                retry_failed: bool = False) -> list[RecoveryResult]:
    """Scan durable records; one failed item does not stop the remaining scan."""
    current = int(time.time()) if now is None else now
    candidates = db.list_recovery_candidates()
    results = []
    for delivery in candidates['deliveries']:
        key = f"delivery:{delivery['intent_id']}"
        try:
            results.append(recover_delivery(db, provider, delivery['intent_id'], now=current))
        except Exception as exc:
            db.record_recovery_event(key, 'query_provider', 'Error',
                                     {'error': str(exc)}, now=current)
            results.append(RecoveryResult(key, 'Error', str(exc)))
    for window in candidates['windows']:
        key = f"window:{window['window_id']}"
        try:
            results.append(recover_window(db, chain, window['window_id'],
                                          now=current, retry_failed=retry_failed))
        except Exception as exc:
            db.record_recovery_event(key, 'inspect_chain', 'Error',
                                     {'error': str(exc)}, now=current)
            results.append(RecoveryResult(key, 'Error', str(exc)))
    return results
