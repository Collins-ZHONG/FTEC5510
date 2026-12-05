"""M5 paired simulation invariants and M2 Gas model checks."""

from pathlib import Path

from experiments.m5_strategy import (
    DATA_PAYEE,
    M2GasCostModel,
    POLICY_NAMES,
    Scenario,
    StrategySimulation,
    _canonical_hash,
    generate_trace,
    simulate,
)


ROOT = Path(__file__).resolve().parents[1]
GAS_FILE = ROOT / 'outputs' / 'v3_m2' / 'gas' / 'gas_comparison.json'


def test_trace_generation_is_deterministic_and_seed_paired():
    first = generate_trace('steady', 17, count=100)
    second = generate_trace('steady', 17, count=100)
    other_seed = generate_trace('steady', 18, count=100)
    assert first['trace_sha256'] == second['trace_sha256']
    assert first['trace_sha256'] != other_seed['trace_sha256']
    assert len(first['requests']) == 100
    assert sum(request['endpoint'] == 'data' for request in first['requests']) in range(35, 66)
    assert all(request['delivery_success'] for request in first['requests'])


def test_m2_gas_model_reproduces_calibration_points_and_extrapolates():
    model = M2GasCostModel(GAS_FILE)
    assert model.estimate_batch('gross_batch', 10, 2) == 165_127
    assert model.estimate_batch('payee_aggregated', 10, 2) == 130_347
    assert model.estimate_individual_cumulative(1) == 104_101
    assert model.estimate_individual_cumulative(50) == 3_782_030
    assert model.estimate_individual_cumulative(51) > 3_782_030


def test_all_m5_policies_reconcile_under_tight_cap_and_gross_matches_lsm_schedule():
    trace = generate_trace('steady', 4, count=120)
    scenario = Scenario('steady_tight_cap', 'steady', 'constant', 'tight', 60)
    model = M2GasCostModel(GAS_FILE)
    results = {policy: simulate(trace, scenario, policy, model) for policy in POLICY_NAMES}
    assert all(row['trace_sha256'] == trace['trace_sha256'] for row in results.values())
    assert all(row['terminal_request_count'] == 120 for row in results.values())
    assert all(row['reconciliation_difference'] == 0 for row in results.values())
    assert all(row['duplicate_settlement_count'] == 0
               and row['missing_settlement_count'] == 0 for row in results.values())
    assert all(row['peak_outstanding_amount'] <= 60 for row in results.values())
    assert all(row['completed_count'] + row['rejected_count'] == 120
               for row in results.values())
    gross, lsm = results['gross_batch'], results['lsm_adaptive']
    assert gross['settlement_transaction_count'] == lsm['settlement_transaction_count']
    assert gross['p50_settlement_wait_seconds'] == lsm['p50_settlement_wait_seconds']
    assert gross['p95_settlement_wait_seconds'] == lsm['p95_settlement_wait_seconds']
    assert gross['simulated_gas_total'] >= lsm['simulated_gas_total']
    assert results['per_purchase']['delayed_completed_count'] > 0


def test_dynamic_gas_multiplier_is_separate_from_gas_units():
    trace = generate_trace('sparse', 2, count=60)
    base = Scenario('sparse', 'sparse', 'constant', 'base', 300)
    dynamic = Scenario('sparse_dynamic_gas', 'sparse', 'dynamic_step', 'base', 300)
    model = M2GasCostModel(GAS_FILE)
    assert base.gas_multiplier(trace['arrival_horizon_seconds'] / 2,
                               trace['arrival_horizon_seconds']) == 1.0
    assert dynamic.gas_multiplier(trace['arrival_horizon_seconds'] / 2,
                                  trace['arrival_horizon_seconds']) == 3.0
    base_result = simulate(trace, base, 'per_purchase', model)
    dynamic_result = simulate(trace, dynamic, 'per_purchase', model)
    assert base_result['simulated_gas_total'] == dynamic_result['simulated_gas_total']
    assert dynamic_result['simulated_fee_index'] >= base_result['simulated_fee_index']


def test_dynamic_gas_drop_wakes_lsm_and_submits_at_switch_time():
    requests = [
        {
            'intent_id': f'gas-wakeup-{index}', 'arrival_at': 74.0,
            'endpoint': 'data', 'provider_id': 'provider-data',
            'payee': DATA_PAYEE, 'amount': 2, 'delivery_success': True,
        }
        for index in range(10)
    ]
    trace = {
        'regime': 'steady', 'seed': 91, 'count': len(requests),
        'arrival_horizon_seconds': 100.0, 'requests': requests,
        'trace_sha256': _canonical_hash(requests),
    }
    scenario = Scenario('gas_wakeup', 'steady', 'dynamic_step', 'base', 300)
    simulation = StrategySimulation(trace, scenario, 'lsm_adaptive', M2GasCostModel(GAS_FILE))

    result = simulation.run()

    assert result['settlement_transaction_count'] == 1
    assert all(request['submitted_at'] == 75.0 for request in simulation.requests.values())
