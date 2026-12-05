"""M1 evidence chain, terminal state, and migration checks."""

import json
from pathlib import Path
import sqlite3

from eth_account import Account
import pytest

from core.crypto import digest_json, sign_record, verify_record
from core.ledger_db import IdempotencyConflict, LedgerDB, PolicyRejected
from core.models import AuthorizationMandate, GatewayAcceptance, PaymentIntent, ServiceQuote, ServiceReceipt
from experiments.run_v3_check import run_v3_check
from services.mock_services import (
    MockServiceError, ServiceDeliveryFailed, ServiceSpec, SignedMockServiceRegistry,
)


@pytest.fixture
def v3(tmp_path):
    owner, agent, gateway, signer, payee, other = (Account.create() for _ in range(6))
    db = LedgerDB(tmp_path / 'gateway.db')
    db.initialize()
    provider = SignedMockServiceRegistry(
        {'data': ServiceSpec('data', 'MockData', 2, payee.address)},
        provider_ids={'data': 'provider-data'}, provider_keys={'data': signer.key},
        trusted_gateway=gateway.address, db_path=tmp_path / 'provider.db',
    )
    mandate = AuthorizationMandate(
        mandate_id='v3-mandate', owner=owner.address, agent=agent.address,
        session_cap=20, max_per_tx=2, allowed_endpoints=('data',), expires_at=500,
    )
    mandate = mandate.model_copy(update={'signature': sign_record(mandate, owner.key)})
    db.register_mandate(
        mandate, trusted_owner=owner.address, endpoint_payees=provider.endpoint_payees(),
        endpoint_providers=provider.endpoint_providers(), trusted_gateway=gateway.address,
    )
    return db, provider, mandate, agent, gateway, signer, other


def records(v3, number=1, *, expires_at=200):
    _, provider, mandate, agent, gateway, _, _ = v3
    params = {'number': number}
    quote = provider.quote('data', params, quote_id=f'quote-{number}', expires_at=expires_at)
    intent = PaymentIntent(
        intent_id=f'intent-{number}', mandate_id=mandate.mandate_id,
        endpoint='data', payee=quote.payee, amount=2, nonce=f'nonce-{number}',
        idempotency_key=f'key-{number}', quote_id=quote.quote_id,
        param_hash=quote.param_hash,
    )
    intent = intent.model_copy(update={'signature': sign_record(intent, agent.key)})
    acceptance = GatewayAcceptance(
        acceptance_id=f'accept-{number}', intent_id=intent.intent_id,
        mandate_id=mandate.mandate_id, provider_id='provider-data',
        reserved_amount=2,
        intent_digest=digest_json(intent.model_dump(mode='json')),
        quote_digest=digest_json(quote.model_dump(mode='json')),
        issued_at=110,
    )
    acceptance = acceptance.model_copy(update={
        'signature': sign_record(acceptance, gateway.key)})
    return quote, intent, acceptance, params


def accepted(v3, number=1):
    quote, intent, acceptance, params = records(v3, number)
    db = v3[0]
    db.admit_and_reserve(intent, quote=quote, now=100)
    db.record_acceptance(acceptance)
    return quote, intent, acceptance, params


def test_quote_binding_and_atomic_reservation(v3):
    db, _, _, _, _, signer, other = v3
    quote, intent, _, _ = records(v3)
    with pytest.raises(PolicyRejected, match='QUOTE_REQUIRED'):
        db.admit_and_reserve(intent, now=100)
    changed_quotes = [quote.model_copy(update=fields) for fields in
                      ({'provider_id': 'different'}, {'amount': 3},
                       {'payee': other.address})]
    for invalid in (quote.model_copy(update={'signature': sign_record(quote, other.key)}),
                    *(changed.model_copy(update={'signature': sign_record(changed, signer.key)})
                      for changed in changed_quotes)):
        with pytest.raises(PolicyRejected, match='INVALID_QUOTE'):
            db.admit_and_reserve(intent, quote=invalid, now=100)
    with pytest.raises(PolicyRejected, match='INVALID_QUOTE'):
        db.admit_and_reserve(intent, quote=quote, now=200)
    assert db.get_mandate_summary('v3-mandate')['used_budget'] == 0
    row, created = db.admit_and_reserve(intent, quote=quote, now=100)
    assert created and row['protocol_version'] == 'v3'
    assert db.admit_and_reserve(intent, quote=quote, now=300)[1] is False
    with pytest.raises(IdempotencyConflict):
        db.admit_and_reserve(intent, quote=quote.model_copy(update={'signature': '0x00'}), now=100)
    evidence = db.get_payment_evidence(intent.intent_id)
    assert evidence['intent_json'] and evidence['quote_json']
    assert evidence['acceptance_json'] is None


def test_acceptance_and_receipt_must_be_verified(v3):
    db, provider, _, _, _, _, other = v3
    quote, intent, acceptance, params = records(v3)
    db.admit_and_reserve(intent, quote=quote, now=100)
    with pytest.raises(PolicyRejected, match='VERIFIED_RECEIPT_REQUIRED'):
        db.mark_payable(intent.intent_id, 'arbitrary', now=101)
    with pytest.raises(PolicyRejected, match='VERIFIED_FAILURE_REQUIRED'):
        db.cancel_payment(intent.intent_id, now=101)
    forged = acceptance.model_copy(update={'signature': sign_record(acceptance, other.key)})
    with pytest.raises(PolicyRejected, match='INVALID_ACCEPTANCE'):
        db.record_acceptance(forged)
    wrong_digest = acceptance.model_copy(update={'quote_digest': '0x' + '00' * 32})
    wrong_digest = wrong_digest.model_copy(update={
        'signature': sign_record(wrong_digest, v3[4].key)})
    with pytest.raises(PolicyRejected, match='INVALID_ACCEPTANCE'):
        db.record_acceptance(wrong_digest)
    with pytest.raises(MockServiceError, match='acceptance'):
        provider.execute_signed(intent, quote, forged, request_params=params, completed_at=120)
    db.record_acceptance(acceptance)
    assert db.record_acceptance(acceptance)['acceptance_json'] == acceptance.model_dump_json()
    with pytest.raises(IdempotencyConflict):
        db.record_acceptance(acceptance.model_copy(update={'acceptance_id': 'other'}))
    receipt, result = provider.execute_signed(
        intent, quote, acceptance, request_params=params, completed_at=120)
    for bad_receipt, bad_result in (
        (receipt.model_copy(update={'signature': sign_record(receipt, other.key)}), result),
        (receipt.model_copy(update={'charged_amount': 0}), result),
        (receipt, {'tampered': True}),
    ):
        with pytest.raises(PolicyRejected, match='INVALID_RECEIPT'):
            db.record_verified_receipt(bad_receipt, bad_result, now=121)
    assert db.get_payment(intent.intent_id)['state'] == 'Reserved'
    assert db.record_verified_receipt(receipt, result, now=121)['state'] == 'Payable'
    assert db.record_verified_receipt(receipt, result, now=122)['state'] == 'Payable'
    assert len(db.get_payment_events(intent.intent_id)) == 2
    with pytest.raises(IdempotencyConflict, match='Conflicting terminal'):
        db.record_verified_receipt(receipt.model_copy(update={'receipt_id': 'other'}), result)


def test_acceptance_cannot_be_reused_for_another_quote_or_intent(v3):
    db, provider, _, agent, _, signer, _ = v3
    quote_a, intent_a, acceptance, params_a = accepted(v3)
    params_b = {'number': 'different'}
    quote_b = provider.quote('data', params_b, quote_id='quote-b', expires_at=200)
    intent_b = intent_a.model_copy(update={
        'quote_id': quote_b.quote_id, 'param_hash': quote_b.param_hash,
        'nonce': 'different-nonce', 'idempotency_key': 'different-key',
    })
    intent_b = intent_b.model_copy(update={'signature': sign_record(intent_b, agent.key)})
    with pytest.raises(MockServiceError, match='acceptance'):
        provider.execute_signed(
            intent_b, quote_b, acceptance, request_params=params_b, completed_at=120)
    assert provider.get_status(intent_a.intent_id) is None

    # A Provider-signed receipt for the substituted request must also fail at the Gateway.
    result_b = {'intent_id': intent_b.intent_id, 'params': params_b, 'status': 'delivered'}
    receipt_b = ServiceReceipt(
        receipt_id='receipt-substituted', intent_id=intent_b.intent_id,
        provider_id='provider-data',
        intent_digest=digest_json(intent_b.model_dump(mode='json')),
        quote_digest=digest_json(quote_b.model_dump(mode='json')),
        delivery_status='DELIVERED', charged_amount=2,
        result_hash=digest_json(result_b), completed_at=120,
    )
    receipt_b = receipt_b.model_copy(update={'signature': sign_record(receipt_b, signer.key)})
    with pytest.raises(PolicyRejected, match='INVALID_RECEIPT'):
        db.record_verified_receipt(receipt_b, result_b, now=121)
    assert db.get_payment(intent_a.intent_id)['state'] == 'Reserved'
    assert db.get_payment_evidence(intent_a.intent_id)['receipt_json'] is None

    receipt_a, result_a = provider.execute_signed(
        intent_a, quote_a, acceptance, request_params=params_a, completed_at=122)
    assert db.record_verified_receipt(receipt_a, result_a, now=123)['state'] == 'Payable'


def test_provider_sqlite_connections_close(v3):
    _, provider, _, _, _, _, _ = v3
    quote, intent, acceptance, params = accepted(v3)
    provider.execute_signed(intent, quote, acceptance, request_params=params, completed_at=120)
    assert provider.get_status(intent.intent_id) is not None
    path = Path(provider.db_path)
    moved = path.with_suffix('.moved')
    path.rename(moved)
    moved.rename(path)


def test_response_loss_preserves_budget_and_provider_status_survives_restart(v3):
    db, provider, _, _, _, _, _ = v3
    quote, intent, acceptance, params = accepted(v3)
    with pytest.raises(ServiceDeliveryFailed, match='response lost'):
        provider.execute_signed(
            intent, quote, acceptance, request_params=params, completed_at=120,
            lose_response=True)
    db.mark_delivery_uncertain(intent.intent_id, reason='Timeout', now=121)
    assert db.get_mandate_summary('v3-mandate')['outstanding_amount'] == 2
    reopened = SignedMockServiceRegistry(
        provider.specs, provider_ids=provider.provider_ids,
        provider_keys=provider.provider_keys, trusted_gateway=provider.trusted_gateway,
        db_path=provider.db_path,
    )
    receipt, result = reopened.get_status(intent.intent_id)
    assert reopened.execute_signed(
        intent, quote, acceptance, request_params=params, completed_at=130) == (receipt, result)
    assert db.record_verified_receipt(receipt, result, now=131)['state'] == 'Payable'
    with sqlite3.connect(provider.db_path) as conn:
        assert conn.execute('SELECT COUNT(*) FROM provider_results').fetchone()[0] == 1


def test_terminal_failure_cancels_and_conflict_is_rejected(v3):
    db, provider, _, _, _, _, _ = v3
    quote, intent, acceptance, params = accepted(v3)
    receipt, result = provider.execute_signed(
        intent, quote, acceptance, request_params=params, completed_at=120,
        terminal_failure=True)
    assert receipt.delivery_status == 'FAILED' and receipt.charged_amount == 0
    assert db.record_verified_receipt(receipt, result, now=121)['state'] == 'Cancelled'
    assert db.get_mandate_summary('v3-mandate')['outstanding_amount'] == 0
    assert db.record_verified_receipt(receipt, result)['state'] == 'Cancelled'
    with pytest.raises(IdempotencyConflict):
        db.record_verified_receipt(receipt, {'different': True})


def test_initialize_migrates_interim_schema(tmp_path):
    path = tmp_path / 'old.db'
    with sqlite3.connect(path) as conn:
        conn.executescript('''
            CREATE TABLE mandates (mandate_id TEXT PRIMARY KEY, mandate_json TEXT NOT NULL,
                trusted_owner TEXT NOT NULL, endpoint_payees_json TEXT NOT NULL,
                session_cap INTEGER NOT NULL, expires_at INTEGER NOT NULL,
                revoked INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE payments (intent_id TEXT PRIMARY KEY, mandate_id TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE, request_payload TEXT NOT NULL,
                endpoint TEXT NOT NULL, payee TEXT NOT NULL, amount INTEGER NOT NULL,
                state TEXT NOT NULL, batch_id TEXT, created_at INTEGER NOT NULL);
            CREATE TABLE batches (batch_id TEXT PRIMARY KEY, mandate_id TEXT NOT NULL,
                total_amount INTEGER NOT NULL, status TEXT NOT NULL,
                records_digest TEXT NOT NULL, tx_hash TEXT);
        ''')
        conn.execute("INSERT INTO mandates (mandate_id, mandate_json, trusted_owner, "
                     "endpoint_payees_json, session_cap, expires_at) "
                     "VALUES ('old', '{}', 'owner', '{}', 10, 500)")
        conn.execute("INSERT INTO payments (intent_id, mandate_id, idempotency_key, "
                     "request_payload, endpoint, payee, amount, state, created_at) "
                     "VALUES ('old-intent', 'old', 'old-key', '{}', 'data', 'payee', 2, 'Reserved', 100)")
    LedgerDB(path).initialize()
    with sqlite3.connect(path) as conn:
        columns = lambda table: {row[1] for row in conn.execute(f'PRAGMA table_info({table})')}
        assert {'admission_cap', 'endpoint_providers_json', 'trusted_gateway'} <= columns('mandates')
        assert 'protocol_version' in columns('payments')
        assert {'provider_id', 'provider_payee'} <= columns('batches')
        assert {'intent_json', 'quote_json', 'receipt_json', 'result_digest'} <= columns('payment_evidence')
        assert conn.execute('SELECT admission_cap FROM mandates WHERE mandate_id = ?',
                            ('old',)).fetchone()[0] == 10
        assert conn.execute('SELECT protocol_version, state FROM payments WHERE intent_id = ?',
                            ('old-intent',)).fetchone() == ('interim', 'Reserved')


def test_v3_e2e_reconciles(tmp_path):
    summary = run_v3_check(db_path=tmp_path / 'gateway.db',
                           provider_db_path=tmp_path / 'provider.db', output_path=None)
    assert summary['reconciliation_diff'] == 0
    assert summary['settled_db'] == 36
    assert summary['remaining_budget'] == 14
    assert summary['evidence_count'] == 5
    assert summary['onchain_event_count'] == 5
    assert summary['onchain_event_amount'] == 36
    assert verify_record(AuthorizationMandate.model_validate_json(json.dumps(summary['mandate'])),
                         summary['trusted_signers']['owner'])
    assert all(item['receipt']['signature'] and item['result_digest']
               for item in summary['signed_evidence'])
    for item in summary['signed_evidence']:
        endpoint = next(p['endpoint'] for p in summary['purchases']
                        if p['intent_id'] == item['intent_id'])
        assert verify_record(PaymentIntent.model_validate(item['intent']),
                             summary['trusted_signers']['agent'])
        assert verify_record(ServiceQuote.model_validate(item['quote']),
                             summary['trusted_signers']['providers'][endpoint]['signer'])
        assert verify_record(GatewayAcceptance.model_validate(item['acceptance']),
                             summary['trusted_signers']['gateway'])
        assert verify_record(ServiceReceipt.model_validate(item['receipt']),
                             summary['trusted_signers']['providers'][endpoint]['signer'])
        assert digest_json(item['result']) == item['result_digest']
    assert len(summary['batches']) == 2
    with sqlite3.connect(tmp_path / 'gateway.db') as conn:
        assert conn.execute('SELECT COUNT(*) FROM payment_evidence WHERE receipt_json IS NOT NULL').fetchone()[0] == 5
