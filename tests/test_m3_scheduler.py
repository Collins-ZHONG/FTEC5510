"""M3 global decision priority, ablations, persistence and EVM integration."""

import json
import sqlite3

import pytest
from eth_account import Account

from core.crypto import digest_json, sign_record
from core.ledger_db import LedgerDB
from core.models import AuthorizationMandate, GatewayAcceptance, PaymentIntent
from core.scheduled_settlement import run_scheduler_tick
from core.scheduler import GasCalibration, LSMAdaptivePolicy, LSMConfig, PayableItem
from experiments.run_m3_check import run_m3_check
from services.mock_services import ServiceSpec, SignedMockServiceRegistry


@pytest.fixture
def gas():
    return GasCalibration(((1, 104_113), (2, 130_347), (5, 209_085), (10, 340_315)),
                          'measured-contract-source')


@pytest.fixture
def payees():
    return Account.create().address, Account.create().address


def item(index, at, payee, *, provider='data', amount=2):
    return PayableItem(f'intent-{index}', provider, amount, at, payee)


def decide(policy, queue, now, *, outstanding=20, cap=100, multiplier=1.0):
    for payable in sorted(queue, key=lambda row: (row.payable_at, row.intent_id)):
        policy.on_payable(payable)
    return policy.decide(queue, now=now, outstanding_amount=outstanding,
                         admission_cap=cap, gas_multiplier=multiplier)


def test_stable_arrivals_wait_then_quiet_period_flushes(gas, payees):
    queue = [item(1, 0.0, payees[0]), item(2, 1.0, payees[1], provider='compute')]
    policy = LSMAdaptivePolicy(gas)
    steady = decide(policy, queue, 2.0)
    quiet = policy.decide(queue, now=9.0, outstanding_amount=20,
                          admission_cap=100, gas_multiplier=1.0)
    assert (steady.submit, steady.reason) == (False, 'WAIT_FOR_ARRIVALS')
    assert (quiet.submit, quiet.reason) == (True, 'PREDICTED_SHORTFALL_FLUSH')
    assert quiet.selected_ids == ('intent-1', 'intent-2')
    assert quiet.snapshot['payee_count'] == 2
    assert policy.estimated_arrival_rate == 1.7


def test_liquidity_uses_global_outstanding_and_never_fabricates_payable(gas, payees):
    policy = LSMAdaptivePolicy(gas)
    queue = [item(1, 0.0, payees[0]), item(2, 1.0, payees[1], provider='compute')]
    pressure = decide(policy, queue, 2.0, outstanding=80, cap=100, multiplier=3.0)
    assert pressure.reason == 'LIQUIDITY_PRESSURE'
    assert pressure.actual_count == 2
    assert pressure.snapshot['target_count'] > pressure.actual_count
    empty = policy.decide([], now=2.0, outstanding_amount=80,
                          admission_cap=100, gas_multiplier=3.0)
    assert not empty.submit and empty.reason == 'NO_PAYABLE'
    assert empty.snapshot['occupancy_ratio'] == 0.8


def test_hard_limits_and_deadline_override_high_gas(gas, payees):
    deadline_policy = LSMAdaptivePolicy(gas, LSMConfig(predict_enabled=False))
    queue = [item(1, 0.0, payees[0])]
    assert decide(deadline_policy, queue, 13.0, multiplier=10.0).reason == 'AGE_DEADLINE_TRIGGER'

    count_policy = LSMAdaptivePolicy(gas, LSMConfig(
        target_batch_size=3, max_batch_count=3, predict_enabled=False))
    count_queue = [item(index, index * 0.1, payees[0]) for index in range(3)]
    assert decide(count_policy, count_queue, 1.0, multiplier=10.0).reason == 'COUNT_LIMIT'

    amount_policy = LSMAdaptivePolicy(gas, LSMConfig(
        max_batch_amount=20, predict_enabled=False))
    amount_queue = [item(1, 0.0, payees[0], amount=15),
                    item(2, 0.1, payees[1], amount=15)]
    limited = decide(amount_policy, amount_queue, 1.0, outstanding=30, multiplier=10.0)
    assert limited.reason == 'AMOUNT_LIMIT'
    assert limited.selected_ids == ('intent-1',)


def test_gas_rise_fall_and_independent_ablations(gas, payees):
    queue = [item(index, index / 10, payees[index % 2],
                  provider='data' if index % 2 else 'compute')
             for index in range(10)]
    config = LSMConfig(predict_enabled=False)
    policy = LSMAdaptivePolicy(gas, config)
    for payable in queue:
        policy.on_payable(payable)
    high = policy.decide(queue, now=1.0, outstanding_amount=20,
                         admission_cap=100, gas_multiplier=3.0)
    recovered = policy.decide(queue, now=1.0, outstanding_amount=20,
                              admission_cap=100, gas_multiplier=1.0)
    assert high.reason == 'WAIT_FOR_ARRIVALS' and high.target_count == 20
    assert recovered.reason == 'TARGET_SIZE_REACHED' and recovered.target_count == 10
    no_gas = LSMAdaptivePolicy(gas, LSMConfig(predict_enabled=False, gas_aware=False))
    assert decide(no_gas, queue, 1.0, multiplier=3.0).reason == 'TARGET_SIZE_REACHED'

    short = queue[:2]
    with_prediction = LSMAdaptivePolicy(gas)
    without_prediction = LSMAdaptivePolicy(gas, LSMConfig(predict_enabled=False))
    assert decide(with_prediction, short, 9.0).reason == 'PREDICTED_SHORTFALL_FLUSH'
    assert decide(without_prediction, short, 9.0).reason == 'WAIT_FOR_ARRIVALS'
    without_liquidity = LSMAdaptivePolicy(
        gas, LSMConfig(predict_enabled=False, liquidity_aware=False))
    assert decide(without_liquidity, short, 2.0, outstanding=80).reason == 'WAIT_FOR_ARRIVALS'
    assert decide(without_liquidity, short, 13.0, outstanding=80).reason == 'AGE_DEADLINE_TRIGGER'


def test_high_gas_does_not_cause_earlier_prediction_flush(gas, payees):
    queue = [item(1, 0.0, payees[0])]
    policy = LSMAdaptivePolicy(gas, LSMConfig(initial_arrival_rate=1.0))
    low = decide(policy, queue, 0.0, multiplier=1.0)
    high = policy.decide(queue, now=0.0, outstanding_amount=20,
                         admission_cap=100, gas_multiplier=3.0)
    assert low.reason == high.reason == 'WAIT_FOR_ARRIVALS'
    assert high.target_count > low.target_count
    assert high.snapshot['normal_target_count'] == low.target_count


def test_oldest_provider_is_selected_from_global_queue(gas, payees):
    slow = item(1, 0.0, payees[0], provider='low-flow')
    fast = [item(index, 1.0 + index / 10, payees[1], provider='high-flow')
            for index in range(2, 8)]
    policy = LSMAdaptivePolicy(gas, LSMConfig(predict_enabled=False))
    decision = decide(policy, [*fast, slow], 13.0)
    assert decision.reason == 'AGE_DEADLINE_TRIGGER'
    assert decision.selected_ids[0] == slow.intent_id
    assert set(decision.selected_ids) == {item.intent_id for item in [slow, *fast]}


def test_m2_calibration_loader_uses_measured_aggregated_gas(tmp_path):
    path = tmp_path / 'gas.json'
    path.write_text(json.dumps({
        'backend': 'EthereumTesterProvider/Py-EVM',
        'contract_source_sha256': 'source',
        'cases': [
            {'payee_count': 1, 'modes': {'payee_aggregated': {'settlement_gas_total': 104_101}}},
            {'payee_count': 2, 'modes': {'payee_aggregated': {'settlement_gas_total': 130_347}}},
        ],
    }), encoding='utf-8')
    calibration = GasCalibration.from_m2_file(path)
    assert calibration.estimate(1) == 104_101
    assert calibration.estimate(2) == 130_347
    assert calibration.estimate(3) == 156_593
    assert calibration.contract_source_sha256 == 'source'
    assert len(calibration.calibration_file_sha256) == 64


def test_policy_instance_cannot_mix_sessions(gas):
    policy = LSMAdaptivePolicy(gas)
    policy.bind_mandate('session-a')
    policy.bind_mandate('session-a')
    with pytest.raises(ValueError, match='one mandate'):
        policy.bind_mandate('session-b')


def test_initialize_backfills_payable_timestamp_for_existing_database(tmp_path):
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
            CREATE TABLE settlement_events (event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                intent_id TEXT NOT NULL, from_state TEXT, to_state TEXT NOT NULL,
                reason TEXT NOT NULL, created_at INTEGER NOT NULL);
            INSERT INTO mandates VALUES ('old', '{}', 'owner', '{}', 10, 500, 0);
            INSERT INTO payments VALUES ('old-intent', 'old', 'key', '{}', 'data',
                'payee', 2, 'Payable', NULL, 100);
            INSERT INTO settlement_events (intent_id, from_state, to_state, reason, created_at)
                VALUES ('old-intent', 'Reserved', 'Payable', 'Delivered', 123);
        ''')
    LedgerDB(path).initialize()
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT payable_at FROM payments WHERE intent_id = ?',
                            ('old-intent',)).fetchone()[0] == 123
        assert conn.execute('SELECT admission_cap FROM mandates WHERE mandate_id = ?',
                            ('old',)).fetchone()[0] == 10


def test_scheduler_snapshot_counts_all_unsettled_states_across_providers(tmp_path):
    owner, agent, data, compute, gateway = (Account.create() for _ in range(5))
    db = LedgerDB(tmp_path / 'snapshot.db')
    db.initialize()
    mandate = AuthorizationMandate(
        mandate_id='session', owner=owner.address, agent=agent.address,
        session_cap=100, max_per_tx=15, allowed_endpoints=('data', 'compute'),
        expires_at=500)
    mandate = mandate.model_copy(update={'signature': sign_record(mandate, owner.key)})
    db.register_mandate(
        mandate, trusted_owner=owner.address,
        endpoint_payees={'data': data.address, 'compute': compute.address},
        endpoint_providers={
            'data': {'provider_id': 'provider-data', 'signer': data.address},
            'compute': {'provider_id': 'provider-compute', 'signer': compute.address}},
        trusted_gateway=gateway.address, admission_cap=60)
    states = [('Reserved', 2, 'data'), ('DeliveryUncertain', 15, 'compute'),
              ('Payable', 2, 'data'), ('Submitted', 15, 'compute'),
              ('Settled', 2, 'data'), ('Cancelled', 15, 'compute')]
    with sqlite3.connect(db.path) as conn:
        for index, (state, amount, endpoint) in enumerate(states):
            conn.execute(
                'INSERT INTO payments '
                '(intent_id, mandate_id, idempotency_key, request_payload, protocol_version, '
                'endpoint, payee, amount, state, created_at, payable_at) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (f'i-{index}', 'session', f'key-{index}', '{}', 'v3', endpoint,
                 data.address if endpoint == 'data' else compute.address,
                 amount, state, 100, 123.5 if state == 'Payable' else None))
    snapshot = db.get_scheduler_snapshot('session')
    assert snapshot['admission_cap'] == 60
    assert snapshot['outstanding_amount'] == 34
    assert len(snapshot['queue']) == 1
    assert snapshot['queue'][0].provider_id == 'provider-data'
    assert snapshot['queue'][0].payable_at == 123.5


def test_single_low_flow_payable_enters_window_at_logged_deadline(tmp_path, gas):
    owner, agent, gateway, provider_account = (Account.create() for _ in range(4))
    db = LedgerDB(tmp_path / 'gateway.db')
    db.initialize()
    service = SignedMockServiceRegistry(
        {'data': ServiceSpec('data', 'Data', 2, provider_account.address)},
        provider_ids={'data': 'provider-data'}, provider_keys={'data': provider_account.key},
        trusted_gateway=gateway.address, db_path=tmp_path / 'service.db')
    mandate = AuthorizationMandate(
        mandate_id='quiet-session', owner=owner.address, agent=agent.address,
        session_cap=20, max_per_tx=2, allowed_endpoints=('data',), expires_at=500)
    mandate = mandate.model_copy(update={'signature': sign_record(mandate, owner.key)})
    db.register_mandate(
        mandate, trusted_owner=owner.address, endpoint_payees=service.endpoint_payees(),
        endpoint_providers=service.endpoint_providers(), trusted_gateway=gateway.address)
    params = {'quiet': True}
    quote = service.quote('data', params, quote_id='quiet-quote', expires_at=300)
    intent = PaymentIntent(
        intent_id='quiet-intent', mandate_id=mandate.mandate_id, endpoint='data',
        payee=quote.payee, amount=2, nonce='quiet-nonce', idempotency_key='quiet-key',
        quote_id=quote.quote_id, param_hash=quote.param_hash)
    intent = intent.model_copy(update={'signature': sign_record(intent, agent.key)})
    db.admit_and_reserve(intent, quote=quote, now=100)
    acceptance = GatewayAcceptance(
        acceptance_id='quiet-accept', intent_id=intent.intent_id,
        mandate_id=mandate.mandate_id, provider_id=quote.provider_id,
        reserved_amount=2, intent_digest=digest_json(intent.model_dump(mode='json')),
        quote_digest=digest_json(quote.model_dump(mode='json')), issued_at=110)
    acceptance = acceptance.model_copy(update={'signature': sign_record(acceptance, gateway.key)})
    db.record_acceptance(acceptance)
    receipt, result = service.execute_signed(
        intent, quote, acceptance, request_params=params, completed_at=120)
    db.record_verified_receipt(receipt, result, now=130.0)

    policy = LSMAdaptivePolicy(gas, LSMConfig(predict_enabled=False))
    first = run_scheduler_tick(
        db, policy, mandate.mandate_id, now=130.0, gas_multiplier=5.0)
    assert first.decision.reason == 'WAIT_FOR_ARRIVALS'
    assert first.next_wakeup_at == 143.0
    assert db.get_payment(intent.intent_id)['state'] == 'Payable'
    due = run_scheduler_tick(
        db, policy, mandate.mandate_id, now=first.next_wakeup_at,
        gas_multiplier=5.0)
    assert due.decision.reason == 'AGE_DEADLINE_TRIGGER'
    assert due.decision.selected_ids == (intent.intent_id,)
    assert due.status == 'Batched'
    assert db.get_payment(intent.intent_id)['state'] == 'Batched'
    assert db.get_scheduler_decisions(mandate.mandate_id)[-1]['window_id'] == due.window_id


def test_global_tick_persists_decisions_and_settles_one_window(tmp_path, gas):
    result = run_m3_check(
        db_path=tmp_path / 'gateway.db', provider_db_path=tmp_path / 'provider.db',
        output_path=None, calibration=gas)
    assert result['reconciliation_diff'] == 0
    assert result['accounting']['settled_db'] == 59
    assert result['accounting']['provider_credits'] == {'data': 14, 'compute': 45}
    assert len(result['decisions']) == 10
    assert all(not decision['submit'] for decision in result['decisions'][:-1])
    last = result['decisions'][-1]
    assert last['reason'] == 'LIQUIDITY_PRESSURE'
    assert last['snapshot']['occupancy_ratio'] == 59 / 60
    assert last['snapshot']['gas_multiplier'] == 3.0
    assert last['target_count'] == 20 and last['actual_count'] == 10
    assert len(result['windows']) == 1
    assert len(result['windows'][0]['groups']) == 2
    assert len(result['windows'][0]['items']) == 10
    assert result['windows'][0]['status'] == 'Settled'
    assert result['chain_receipts'][0]['parsed']['total'] == 59
    assert LedgerDB(tmp_path / 'gateway.db').get_scheduler_decisions('mandate-v3-m3') == result['decisions']
