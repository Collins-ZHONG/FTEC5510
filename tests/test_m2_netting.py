"""M2 aggregation and window state invariants."""

import sqlite3

from eth_account import Account
from eth_utils import keccak
import pytest

from core.crypto import digest_json, sign_record, verify_record
from core.ledger_db import IdempotencyConflict, InvalidStateTransition, LedgerDB, PolicyRejected
from core.models import AuthorizationMandate, GatewayAcceptance, PaymentIntent, ServiceQuote, ServiceReceipt
from core.netting import PayableEntry, net_payable_entries
from experiments.bench_m2_gas import run_benchmark
from experiments.verify_m2_gas import verify_gas_file
from experiments.run_m2_check import run_m2_check
from services.mock_services import ServiceSpec, SignedMockServiceRegistry


def entry(intent_id, mandate_id='session', *, amount=2, payee=None):
    address = payee or Account.create().address
    return PayableEntry(intent_id, mandate_id, 'provider-data', address, amount,
                        '0x' + 'ab' * 32, verified_receipt=True)


def test_netting_is_deterministic_and_conserves_amount():
    payee_a, payee_b = Account.create().address, Account.create().address
    rows = [entry('c', payee=payee_a), entry('a', payee=payee_b, amount=15),
            entry('b', payee=payee_a)]
    first = net_payable_entries('window', 'session', rows)
    second = net_payable_entries('window', 'session', rows[::-1])
    assert first == second
    assert first.total_amount == 19
    assert sorted(group['amount'] for group in first.groups) == [4, 15]
    assert [item['intent_id'] for item in first.items] == ['a', 'b', 'c']
    assert first.records_digest != net_payable_entries('other', 'session', rows).records_digest


@pytest.mark.parametrize('changes', [
    {'state': 'Reserved'}, {'protocol_version': 'interim'},
    {'receipt_status': 'FAILED'}, {'verified_receipt': False},
    {'amount': 0}, {'receipt_hash': 'not-a-hash'}, {'mandate_id': 'other'},
])
def test_netting_rejects_unqualified_entries(changes):
    row = entry('one')
    with pytest.raises(ValueError):
        net_payable_entries('window', 'session', [PayableEntry(**{**vars(row), **changes})])


def test_netting_rejects_duplicate_intent():
    row = entry('one')
    with pytest.raises(ValueError):
        net_payable_entries('window', 'session', [row, row])


@pytest.fixture
def gateway(tmp_path):
    owner, agent, gateway_account, signer, second_signer, payee = (
        Account.create() for _ in range(6))
    db = LedgerDB(tmp_path / 'gateway.db')
    db.initialize()
    service = SignedMockServiceRegistry(
        {'data': ServiceSpec('data', 'Data', 2, payee.address),
         'compute': ServiceSpec('compute', 'Compute', 2, payee.address)},
        provider_ids={'data': 'provider-data', 'compute': 'provider-compute'},
        provider_keys={'data': signer.key, 'compute': second_signer.key},
        trusted_gateway=gateway_account.address, db_path=tmp_path / 'service.db')
    for mandate_id in ('session', 'other-session'):
        mandate = AuthorizationMandate(
            mandate_id=mandate_id, owner=owner.address, agent=agent.address,
            session_cap=20, max_per_tx=2,
            allowed_endpoints=('data', 'compute'), expires_at=500)
        mandate = mandate.model_copy(update={'signature': sign_record(mandate, owner.key)})
        db.register_mandate(mandate, trusted_owner=owner.address,
                            endpoint_payees=service.endpoint_payees(),
                            endpoint_providers=service.endpoint_providers(),
                            trusted_gateway=gateway_account.address)

    def purchase(index, *, mandate_id='session', endpoint='data', finalize=True):
        params = {'index': index}
        quote = service.quote(endpoint, params, quote_id=f'q-{index}', expires_at=200)
        intent = PaymentIntent(
            intent_id=f'intent-{index}', mandate_id=mandate_id, endpoint=endpoint,
            payee=payee.address, amount=2, nonce=f'n-{index}',
            idempotency_key=f'key-{index}', quote_id=quote.quote_id,
            param_hash=quote.param_hash)
        intent = intent.model_copy(update={'signature': sign_record(intent, agent.key)})
        db.admit_and_reserve(intent, quote=quote, now=100)
        if finalize:
            acceptance = GatewayAcceptance(
                acceptance_id=f'a-{index}', intent_id=intent.intent_id,
                mandate_id=mandate_id, provider_id=quote.provider_id, reserved_amount=2,
                intent_digest=digest_json(intent.model_dump(mode='json')),
                quote_digest=digest_json(quote.model_dump(mode='json')), issued_at=110)
            acceptance = acceptance.model_copy(update={
                'signature': sign_record(acceptance, gateway_account.key)})
            db.record_acceptance(acceptance)
            receipt, result = service.execute_signed(
                intent, quote, acceptance, request_params=params, completed_at=120)
            db.record_verified_receipt(receipt, result, now=130)
        return intent.intent_id

    return db, purchase


def test_window_rejects_unqualified_cross_session_and_tampered_evidence(gateway):
    db, purchase = gateway
    good = purchase(1)
    reserved = purchase(2, finalize=False)
    other = purchase(3, mandate_id='other-session')
    with pytest.raises(PolicyRejected, match='V3_PAYABLE_REQUIRED'):
        db.create_settlement_window('session', 'bad-state', [good, reserved])
    with pytest.raises(PolicyRejected, match='MANDATE_MISMATCH'):
        db.create_settlement_window('session', 'cross', [good, other])
    with pytest.raises(ValueError):
        db.create_settlement_window('session', 'duplicate', [good, good])
    with sqlite3.connect(db.path) as conn:
        conn.execute('UPDATE payment_evidence SET result_digest = ? WHERE intent_id = ?',
                     ('0x' + '00' * 32, good))
    with pytest.raises(PolicyRejected, match='INVALID_PAYMENT_EVIDENCE'):
        db.create_settlement_window('session', 'tampered', [good])
    with pytest.raises(PolicyRejected, match='INVALID_PAYMENT_EVIDENCE'):
        db.create_batch('session', 'tampered-direct', [good], '0x' + 'ab' * 32,
                        provider_id='provider-data')
    assert db.get_payment(good)['state'] == 'Payable'


def test_window_mapping_replay_and_chain_event_checks(gateway):
    db, purchase = gateway
    first, second = purchase(1), purchase(2)
    window = db.create_settlement_window('session', 'window-1', [second, first], now=140)
    assert window['total_amount'] == 4
    assert len(window['groups']) == len(window['batches']) == 1
    assert [item['intent_id'] for item in window['items']] == [first, second]
    assert db.create_settlement_window('session', 'window-1', [first, second]) == window
    with pytest.raises(IdempotencyConflict):
        db.create_settlement_window('session', 'window-1', [first])
    with pytest.raises(PolicyRejected, match='WINDOW_BATCH'):
        db.mark_batch_submitted(window['batches'][0]['batch_id'], '0xabc')
    with pytest.raises(PolicyRejected, match='ALREADY_ASSIGNED_TO_WINDOW'):
        db.create_batch('session', 'different-batch', [first], '0xabc', provider_id='provider-data')
    receipt = {
        'status': 1, 'transaction_hash': '0x' + '12' * 32,
        'session_id': '0x' + keccak(text='session').hex(),
        'batch_id': '0x' + keccak(text='window-1').hex(), 'total': 4,
        'payments': [{'payee': window['groups'][0]['payee'], 'amount': 4}],
    }
    wrong = {**receipt, 'payments': [{'payee': window['groups'][0]['payee'], 'amount': 3}]}
    with pytest.raises(PolicyRejected, match='CHAIN_RECEIPT_MISMATCH'):
        db.mark_window_submitted('window-1', wrong)
    assert db.get_payment(first)['state'] == 'Batched'
    submitted = db.mark_window_submitted('window-1', receipt, now=150)
    assert submitted['status'] == 'Submitted'
    assert db.mark_window_submitted('window-1', receipt) == submitted
    with pytest.raises(PolicyRejected, match='WINDOW_BATCH'):
        db.mark_batch_settled(window['batches'][0]['batch_id'], receipt['transaction_hash'])
    with pytest.raises(InvalidStateTransition, match='hash mismatch'):
        db.mark_window_settled('window-1', '0xwrong')
    settled = db.mark_window_settled('window-1', receipt['transaction_hash'], now=151)
    assert settled['status'] == 'Settled'
    assert db.mark_window_settled('window-1', receipt['transaction_hash']) == settled
    assert db.get_mandate_summary('session')['settled_amount'] == 4
    with pytest.raises(PolicyRejected, match='ALREADY_BATCHED'):
        db.create_settlement_window('session', 'window-2', [first])


def test_two_providers_same_payee_share_one_chain_group(gateway):
    db, purchase = gateway
    data = purchase(1, endpoint='data')
    compute = purchase(2, endpoint='compute')
    window = db.create_settlement_window('session', 'shared-payee', [compute, data])
    assert len(window['groups']) == 1
    assert window['groups'][0]['amount'] == 4
    assert len(window['batches']) == 2
    assert {batch['provider_id'] for batch in window['batches']} == {
        'provider-data', 'provider-compute'}
    assert {item['payee'] for item in window['items']} == {window['groups'][0]['payee']}


def test_ten_purchase_chain_reconciles(tmp_path):
    result = run_m2_check(db_path=tmp_path / 'ledger.db',
                          provider_db_path=tmp_path / 'provider.db', output_path=None)
    assert result['reconciliation_diff'] == 0
    assert result['accounting']['settled_db'] == 59
    assert result['accounting']['provider_credits'] == {'data': 14, 'compute': 45}
    assert result['accounting']['state_counts'] == {'Settled': 10}
    assert sorted(group['amount'] for group in result['window']['groups']) == [14, 45]
    assert len(result['window']['items']) == 10
    assert len(result['chain_receipt']['payments']) == 2
    items = {item['intent_id']: item for item in result['window']['items']}
    for evidence in result['signed_evidence']:
        intent_id = evidence['intent_id']
        endpoint = evidence['intent']['endpoint']
        signer = result['trusted_signers']['providers'][endpoint]['signer']
        assert verify_record(PaymentIntent.model_validate(evidence['intent']),
                             result['trusted_signers']['agent'])
        assert verify_record(ServiceQuote.model_validate(evidence['quote']), signer)
        assert verify_record(GatewayAcceptance.model_validate(evidence['acceptance']),
                             result['trusted_signers']['gateway'])
        receipt = ServiceReceipt.model_validate(evidence['receipt'])
        assert verify_record(receipt, signer)
        assert digest_json(receipt.model_dump(mode='json')) == items[intent_id]['receipt_hash']
        assert digest_json(evidence['result']) == evidence['result_digest']


def test_gas_raw_receipts_recalculate_metrics(tmp_path):
    result = run_benchmark(sizes=(5,), payee_counts=(2,), output_dir=tmp_path / 'gas')
    case = result['cases'][0]
    assert case['size'] == 5 and case['payee_count'] == 2
    assert (tmp_path / 'gas' / 'gas_comparison.svg').exists()
    for mode in case['modes'].values():
        receipts = mode['settlement_receipts']
        assert all(item['status'] == 1 for item in receipts)
        assert mode['settlement_gas_total'] == sum(item['receipt']['gasUsed'] for item in receipts)
        assert mode['gas_per_purchase'] == mode['settlement_gas_total'] / 5
        assert sum(sum(item['amounts']) for item in receipts) == case['workload_total']
    assert case['modes']['individual']['settlement_transactions'] == 5
    assert case['modes']['gross_batch']['settlement_transactions'] == 1
    assert case['modes']['payee_aggregated']['settlement_transactions'] == 1
    assert len(case['modes']['payee_aggregated']['settlement_receipts'][0]['payees']) == 2
    assert verify_gas_file(tmp_path / 'gas' / 'gas_comparison.json')[0]['net_gas'] == (
        case['modes']['payee_aggregated']['settlement_gas_total'])
