"""Paired event simulation for the frozen M5 settlement strategy experiment."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import heapq
import json
import math
from pathlib import Path
import random
from typing import Any

from core.scheduler import (
    AdaptivePolicy,
    FixedCountPolicy,
    FixedIntervalPolicy,
    GasCalibration,
    LSMAdaptivePolicy,
    LSMConfig,
    PayableItem,
    PerPurchasePolicy,
    PolicyConfig,
)


PURCHASES_PER_TRACE = 1_000
EVALUATION_SEEDS = tuple(range(1, 31))
ARRIVAL_RATES = {'steady': 2.0, 'sparse': 0.15}
DATA_PAYEE = '0x' + hashlib.sha256(b'ftec5510-m5-data-payee').hexdigest()[:40]
COMPUTE_PAYEE = '0x' + hashlib.sha256(b'ftec5510-m5-compute-payee').hexdigest()[:40]
POLICY_NAMES = (
    'per_purchase', 'fixed_count', 'fixed_interval', 'original_adaptive',
    'gross_batch', 'lsm_adaptive', 'lsm_no_prediction',
    'lsm_no_liquidity', 'lsm_no_gas',
)
POLICY_LABELS = {
    'per_purchase': 'Per purchase', 'fixed_count': 'Fixed count',
    'fixed_interval': 'Fixed interval', 'original_adaptive': 'Original adaptive',
    'gross_batch': 'Gross batch', 'lsm_adaptive': 'LSM adaptive',
    'lsm_no_prediction': 'LSM no prediction',
    'lsm_no_liquidity': 'LSM no liquidity', 'lsm_no_gas': 'LSM no Gas',
}
RESULT_METRICS = (
    'settlement_transaction_count', 'simulated_gas_total', 'simulated_gas_per_purchase',
    'simulated_fee_index', 'p50_settlement_wait_seconds',
    'p95_settlement_wait_seconds', 'peak_outstanding_amount', 'completed_rate',
    'delayed_rate', 'rejected_rate', 'reconciliation_difference',
)


def _canonical_hash(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(',', ':'),
                     ensure_ascii=True, allow_nan=False).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _burst_arrivals(rng: random.Random, count: int) -> list[float]:
    arrivals = []
    current = 0.0
    while len(arrivals) < count:
        phase = current % 60.0
        rate = 5.0 if phase < 20.0 else 0.1
        boundary = current + (20.0 - phase if phase < 20.0 else 60.0 - phase)
        candidate = current + rng.expovariate(rate)
        if candidate < boundary:
            current = candidate
            arrivals.append(current)
        else:
            current = boundary
    return arrivals


def generate_trace(regime: str, seed: int, *, count: int = PURCHASES_PER_TRACE) -> dict:
    """Generate one immutable arrival/provider/price/outcome trace."""
    if count <= 0 or seed <= 0:
        raise ValueError('count and seed must be positive')
    arrival_rng = random.Random(seed)
    service_rng = random.Random(seed + 1_000_003)
    if regime in ARRIVAL_RATES:
        rate = ARRIVAL_RATES[regime]
        arrivals = []
        current = 0.0
        for _ in range(count):
            current += arrival_rng.expovariate(rate)
            arrivals.append(current)
    elif regime == 'bursty':
        arrivals = _burst_arrivals(arrival_rng, count)
    else:
        raise ValueError(f'Unknown arrival regime: {regime}')

    requests = []
    for index, arrival in enumerate(arrivals):
        endpoint = 'data' if service_rng.random() < 0.5 else 'compute'
        requests.append({
            'intent_id': f'{regime}-{seed:02d}-{index:04d}',
            'arrival_at': arrival,
            'endpoint': endpoint,
            'provider_id': f'provider-{endpoint}',
            'payee': DATA_PAYEE if endpoint == 'data' else COMPUTE_PAYEE,
            'amount': 2 if endpoint == 'data' else 15,
            # The frozen protocol compares settlement policies on successful deliveries.
            'delivery_success': True,
        })
    return {
        'regime': regime, 'seed': seed, 'count': count,
        'arrival_horizon_seconds': arrivals[-1],
        'requests': requests,
        'trace_sha256': _canonical_hash(requests),
    }


def load_trace_file(path: str | Path) -> dict:
    payload = json.loads(Path(path).read_text(encoding='utf-8'))
    requests = payload['requests']
    if _canonical_hash(requests) != payload.get('trace_sha256'):
        raise ValueError(f'Trace hash mismatch: {path}')
    return payload


class M2GasCostModel:
    """Piecewise linear cost surfaces fitted only to successful M2 receipts."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        raw = self.path.read_bytes()
        data = json.loads(raw.decode('utf-8'))
        if data.get('backend') != 'EthereumTesterProvider/Py-EVM':
            raise ValueError('M5 Gas model requires local-EVM M2 calibration')
        self.file_sha256 = hashlib.sha256(raw).hexdigest()
        self.calibration_file_sha256 = self.file_sha256
        self.contract_source_sha256 = data['contract_source_sha256']
        self.solidity_version = data['solidity_version']
        self.optimizer = data['optimizer']
        contract_source = Path(__file__).resolve().parents[1] / 'contracts' / 'SettlementLedger.sol'
        if hashlib.sha256(contract_source.read_bytes()).hexdigest() != self.contract_source_sha256:
            raise ValueError('M2 Gas calibration does not match SettlementLedger.sol')
        if (self.solidity_version != '0.8.20'
                or self.optimizer != {'enabled': True, 'runs': 200}):
            raise ValueError('M2 Gas calibration compiler settings do not match the frozen setup')
        self.grid: dict[str, dict[int, dict[int, float]]] = {
            'individual': {}, 'gross_batch': {}, 'payee_aggregated': {},
        }
        self.individual_curve: dict[int, float] = {}
        for case in data['cases']:
            size, payees = int(case['size']), int(case['payee_count'])
            for mode in self.grid:
                gas = case['modes'][mode]['settlement_gas_total']
                self.grid[mode].setdefault(payees, {})[size] = float(gas)
            if payees <= 2:
                self.individual_curve[size] = max(
                    self.individual_curve.get(size, 0.0),
                    float(case['modes']['individual']['settlement_gas_total']))
        if not self.grid['gross_batch']:
            raise ValueError('M2 calibration lacks gross batch receipts')

    def _calibrated_payee_count(self, mode: str, payee_count: int) -> int:
        available = sorted(self.grid[mode])
        for count in available:
            if count >= payee_count:
                return count
        return available[-1]

    def _by_size(self, mode: str, size: int, payee_count: int) -> float:
        calibrated_count = self._calibrated_payee_count(mode, payee_count)
        points = sorted(self.grid[mode][calibrated_count].items())
        if mode == 'payee_aggregated':
            return max(gas for _, gas in points)
        if len(points) == 1:
            n, gas = points[0]
            return gas * size / n
        if size <= points[0][0]:
            (n0, g0), (n1, g1) = points[:2]
        elif size >= points[-1][0]:
            (n0, g0), (n1, g1) = points[-2:]
        else:
            (n0, g0), (n1, g1) = next(
                (left, right) for left, right in zip(points, points[1:])
                if left[0] <= size <= right[0])
        slope = (g1 - g0) / (n1 - n0)
        return max(1.0, g0 + slope * (size - n0))

    def estimate_batch(self, mode: str, purchase_count: int, payee_count: int) -> int:
        if mode not in self.grid or purchase_count <= 0 or payee_count <= 0:
            raise ValueError('Invalid Gas model query')
        return math.ceil(self._by_size(mode, purchase_count, payee_count))

    def estimate(self, payee_count: int) -> int:
        """GasCalibration-compatible estimate used by the M3 LSM decision policy."""
        return self.estimate_batch('payee_aggregated', 10, payee_count)

    def estimate_individual_cumulative(self, purchase_count: int) -> int:
        """Cumulative one-purchase transactions anchored to the paired two-payee profile."""
        if purchase_count <= 0:
            return 0
        points = sorted(self.individual_curve.items())
        if purchase_count <= points[0][0]:
            return math.ceil(points[0][1] * purchase_count / points[0][0])
        if purchase_count >= points[-1][0]:
            (n0, g0), (n1, g1) = points[-2:]
        else:
            (n0, g0), (n1, g1) = next(
                (left, right) for left, right in zip(points, points[1:])
                if left[0] <= purchase_count <= right[0])
        slope = (g1 - g0) / (n1 - n0)
        return math.ceil(g0 + slope * (purchase_count - n0))

    def metadata(self) -> dict:
        return {
            'source_file': str(self.path.as_posix()),
            'source_file_sha256': self.file_sha256,
            'contract_source_sha256': self.contract_source_sha256,
            'solidity_version': self.solidity_version,
            'optimizer': self.optimizer,
            'method': ('piecewise linear interpolation/extrapolation in purchase count '
                       'using M2 successful local-EVM receipts; payee count rounds up to '
                       'the next measured grid point for batch modes; aggregate mode uses the '
                       'maximum equal-payee measurement because Gas depends on aggregated payees. '
                       'Per-purchase mode differences the cumulative M2 individual-receipt '
                       'curve, anchored to the two-payee trace profile'),
            'individual_cumulative_curve': {
                str(size): gas for size, gas in sorted(self.individual_curve.items())},
            'measured_grid': {
                mode: {str(payees): {str(size): gas for size, gas in sorted(points.items())}
                       for payees, points in sorted(by_payee.items())}
                for mode, by_payee in self.grid.items()
            },
        }


@dataclass(frozen=True)
class Scenario:
    name: str
    regime: str
    fee_condition: str
    cap_condition: str
    admission_cap: int

    def gas_multiplier(self, now: float, horizon: float) -> float:
        if self.fee_condition == 'constant':
            return 1.0
        if self.fee_condition != 'dynamic_step':
            raise ValueError(self.fee_condition)
        fraction = now / max(horizon, 1e-9)
        return 3.0 if 0.25 <= fraction < 0.75 else 1.0


def build_scenarios() -> tuple[Scenario, ...]:
    result = []
    for regime in ('steady', 'sparse', 'bursty'):
        result.append(Scenario(regime, regime, 'constant', 'base', 300))
        result.append(Scenario(f'{regime}_dynamic_gas', regime,
                               'dynamic_step', 'base', 300))
        result.append(Scenario(f'{regime}_tight_cap', regime,
                               'constant', 'tight', 60))
    return tuple(result)


def _policy_objects(gas: M2GasCostModel) -> dict[str, dict]:
    common = PolicyConfig(
        target_batch_size=10, interval_seconds=6.0,
        max_wait_seconds=15.0, confirmation_allowance_seconds=2.0,
        max_batch_amount=200, measured_batch_gas=200_000,
        target_gas_per_purchase=20_000, ewma_alpha=0.3,
        initial_arrival_rate=2.0,
    )
    return {
        'per_purchase': {'kind': 'per_purchase', 'gas_mode': 'individual',
                         'policy': PerPurchasePolicy(common)},
        'fixed_count': {'kind': 'provider', 'gas_mode': 'gross_batch',
                        'policy_factory': lambda: FixedCountPolicy(common)},
        'fixed_interval': {'kind': 'provider', 'gas_mode': 'gross_batch',
                           'policy_factory': lambda: FixedIntervalPolicy(common)},
        'original_adaptive': {'kind': 'adaptive_provider', 'gas_mode': 'gross_batch',
                              'policy_factory': lambda: AdaptivePolicy(common)},
        'gross_batch': {'kind': 'lsm', 'gas_mode': 'gross_batch',
                        'policy': LSMAdaptivePolicy(gas, LSMConfig())},
        'lsm_adaptive': {'kind': 'lsm', 'gas_mode': 'payee_aggregated',
                         'policy': LSMAdaptivePolicy(gas, LSMConfig())},
        'lsm_no_prediction': {
            'kind': 'lsm', 'gas_mode': 'payee_aggregated',
            'policy': LSMAdaptivePolicy(gas, replace(LSMConfig(), predict_enabled=False)),
        },
        'lsm_no_liquidity': {
            'kind': 'lsm', 'gas_mode': 'payee_aggregated',
            'policy': LSMAdaptivePolicy(gas, replace(LSMConfig(), liquidity_aware=False)),
        },
        'lsm_no_gas': {
            'kind': 'lsm', 'gas_mode': 'payee_aggregated',
            'policy': LSMAdaptivePolicy(gas, replace(LSMConfig(), gas_aware=False)),
        },
    }


class StrategySimulation:
    def __init__(self, trace: dict, scenario: Scenario, policy_name: str,
                 gas_model: M2GasCostModel, *, confirmation_delay: float = 2.0,
                 max_admission_wait: float = 15.0):
        self.trace = trace
        self.scenario = scenario
        self.policy_name = policy_name
        self.gas_model = gas_model
        self.confirmation_delay = confirmation_delay
        self.max_admission_wait = max_admission_wait
        self.horizon = trace['arrival_horizon_seconds']
        self.session_cap = sum(request['amount'] for request in trace['requests'])
        self.policy_spec = _policy_objects(gas_model)[policy_name]
        self.policy = self.policy_spec.get('policy')
        self.provider_policies: dict[str, Any] = {}
        self.provider_queues: dict[str, list[PayableItem]] = {}
        self.global_queue: list[PayableItem] = []
        self.requests = {item['intent_id']: {**item, 'state': 'NotArrived',
                                             'admitted_at': None, 'payable_at': None}
                         for item in trace['requests']}
        self.outstanding = 0
        self.peak_outstanding = 0
        self.admission_queue: list[dict] = []
        self.heap: list[tuple[float, int, int, str, Any]] = []
        self.sequence = 0
        self.interval_scheduled: dict[str, float] = {}
        self.transaction_count = 0
        self.gas_total = 0
        self.individual_purchase_count = 0
        self.fee_index = 0.0
        self.completed_count = 0
        self.rejected_count = 0
        self.delayed_completed_count = 0
        self.settled_amount = 0
        self.payee_credits: dict[str, int] = {}
        self.waits: list[float] = []
        self.settlement_occurrences: dict[str, int] = {}

    def _push(self, at: float, priority: int, kind: str, payload: Any) -> None:
        self.sequence += 1
        heapq.heappush(self.heap, (at, priority, self.sequence, kind, payload))

    def _item(self, intent_id: str) -> PayableItem:
        request = self.requests[intent_id]
        return PayableItem(intent_id, request['provider_id'], request['amount'],
                           request['payable_at'], request['payee'])

    def _policy_for_provider(self, provider_id: str):
        if provider_id not in self.provider_policies:
            self.provider_policies[provider_id] = self.policy_spec['policy_factory']()
        return self.provider_policies[provider_id]

    def _accept(self, request: dict, now: float) -> None:
        if self.outstanding + request['amount'] > self.scenario.admission_cap:
            raise AssertionError('admission cap exceeded')
        request['state'] = 'Payable'
        request['admitted_at'] = now
        request['payable_at'] = now
        self.outstanding += request['amount']
        self.peak_outstanding = max(self.peak_outstanding, self.outstanding)
        item = self._item(request['intent_id'])
        self.global_queue.append(item)
        self.provider_queues.setdefault(item.provider_id, []).append(item)
        self._push(now + 13.0, 3, 'policy_deadline', item.provider_id)
        kind = self.policy_spec['kind']
        if kind == 'lsm':
            self.policy.on_payable(item)
            self._evaluate_global(now)
        else:
            if kind == 'adaptive_provider':
                self._policy_for_provider(item.provider_id).on_payable(item)
            if kind == 'per_purchase':
                self._submit([item.intent_id], now, 'individual')
            else:
                self._evaluate_provider(item.provider_id, now)
                if kind == 'provider':
                    self._schedule_interval(item.provider_id, now)

    def _enqueue_or_admit(self, request: dict, now: float) -> None:
        request['state'] = 'WaitingAdmission'
        request['admission_deadline'] = request['arrival_at'] + self.max_admission_wait
        if not self.admission_queue and self.outstanding + request['amount'] <= self.scenario.admission_cap:
            self._accept(request, now)
            return
        self.admission_queue.append(request)
        self._push(request['admission_deadline'], 4, 'admission_timeout', request['intent_id'])
        self._drain_admission_queue(now)

    def _drain_admission_queue(self, now: float) -> None:
        while self.admission_queue:
            request = self.admission_queue[0]
            if self.outstanding + request['amount'] <= self.scenario.admission_cap:
                self.admission_queue.pop(0)
                self._accept(request, now)
                continue
            expired = [item for item in self.admission_queue
                       if item['admission_deadline'] <= now]
            if expired:
                expired_ids = {item['intent_id'] for item in expired}
                for item in expired:
                    item['state'] = 'Rejected'
                    item['rejected_at'] = now
                    self.rejected_count += 1
                self.admission_queue = [item for item in self.admission_queue
                                        if item['intent_id'] not in expired_ids]
                continue
            break

    @staticmethod
    def _select_prefix(items: list[PayableItem], *, max_count: int = 50,
                       max_amount: int = 200, exact_count: int | None = None) -> list[PayableItem]:
        selected = []
        total = 0
        for item in items:
            if len(selected) >= max_count or (exact_count is not None
                                                and len(selected) >= exact_count):
                break
            if total + item.amount > max_amount:
                break
            selected.append(item)
            total += item.amount
        return selected

    def _remove_pending(self, intent_ids: set[str]) -> None:
        self.global_queue = [item for item in self.global_queue
                             if item.intent_id not in intent_ids]
        for provider, items in list(self.provider_queues.items()):
            self.provider_queues[provider] = [item for item in items
                                              if item.intent_id not in intent_ids]

    def _submit(self, intent_ids: list[str], now: float, gas_mode: str) -> None:
        if not intent_ids:
            raise AssertionError('Cannot submit an empty batch')
        selected = [self.requests[intent_id] for intent_id in intent_ids]
        if len(set(intent_ids)) != len(intent_ids) or any(item['state'] != 'Payable'
                                                          for item in selected):
            raise AssertionError('Duplicate or non-payable settlement item')
        if any(self.settlement_occurrences.get(item['intent_id'], 0) != 0
               for item in selected):
            raise AssertionError('A purchase was submitted more than once')
        for item in selected:
            self.settlement_occurrences[item['intent_id']] = 1
        total = sum(item['amount'] for item in selected)
        if total > 200 or len(selected) > 50:
            raise AssertionError('Settlement hard limit exceeded')
        payees = {item['payee'] for item in selected}
        count = len(selected)
        if gas_mode == 'individual':
            transaction_count = count
            before = self.gas_model.estimate_individual_cumulative(
                self.individual_purchase_count)
            self.individual_purchase_count += count
            after = self.gas_model.estimate_individual_cumulative(
                self.individual_purchase_count)
            gas_units = max(0, after - before)
        elif gas_mode == 'gross_batch':
            transaction_count = 1
            gas_units = self.gas_model.estimate_batch('gross_batch', count, len(payees))
        elif gas_mode == 'payee_aggregated':
            transaction_count = 1
            gas_units = self.gas_model.estimate_batch('payee_aggregated', count, len(payees))
        else:
            raise ValueError(f'Unknown settlement gas mode: {gas_mode}')
        multiplier = self.scenario.gas_multiplier(now, self.horizon)
        self.transaction_count += transaction_count
        self.gas_total += gas_units
        self.fee_index += gas_units * multiplier
        for item in selected:
            item['state'] = 'Submitted'
            item['submitted_at'] = now
        self._remove_pending(set(intent_ids))
        self._push(now + self.confirmation_delay, 0, 'confirmation', intent_ids)

    def _evaluate_global(self, now: float) -> None:
        while self.global_queue:
            decision = self.policy.decide(
                self.global_queue, now=now, outstanding_amount=self.outstanding,
                admission_cap=self.scenario.admission_cap,
                gas_multiplier=self.scenario.gas_multiplier(now, self.horizon),
            )
            if not decision.submit:
                return
            ids = list(decision.selected_ids)
            if not ids:
                raise AssertionError('LSM submitted without selected intent IDs')
            self._submit(ids, now, self.policy_spec['gas_mode'])

    def _evaluate_provider(self, provider_id: str, now: float) -> None:
        items = self.provider_queues.get(provider_id, [])
        while items:
            if self.policy_spec['kind'] == 'adaptive_provider':
                policy = self._policy_for_provider(provider_id)
            elif 'policy_factory' in self.policy_spec:
                policy = self.policy_spec['policy_factory']()
            else:
                policy = self.policy_spec['policy']
            decision = policy.decide(items, now)
            if not decision.submit:
                return
            exact_count = (policy.config.target_batch_size
                           if decision.reason == 'TARGET_SIZE_REACHED'
                           and isinstance(policy, FixedCountPolicy) else None)
            selected = self._select_prefix(items, exact_count=exact_count)
            if not selected:
                raise AssertionError('Baseline policy triggered without a valid batch')
            self._submit([item.intent_id for item in selected], now,
                         self.policy_spec['gas_mode'])
            items = self.provider_queues.get(provider_id, [])

    def _schedule_interval(self, provider_id: str, now: float) -> None:
        items = self.provider_queues.get(provider_id, [])
        if not items or provider_id in self.interval_scheduled:
            return
        oldest = min(item.payable_at for item in items)
        due = (math.floor(oldest / 6.0) + 1) * 6.0
        if due <= now:
            due = (math.floor(now / 6.0) + 1) * 6.0
        self.interval_scheduled[provider_id] = due
        self._push(due, 2, 'interval_tick', provider_id)

    def _confirmation(self, intent_ids: list[str], now: float) -> None:
        for intent_id in intent_ids:
            request = self.requests[intent_id]
            if request['state'] != 'Submitted':
                raise AssertionError('Confirmation does not match a submitted request')
            request['state'] = 'Settled'
            request['confirmed_at'] = now
            self.outstanding -= request['amount']
            self.settled_amount += request['amount']
            self.payee_credits[request['payee']] = (
                self.payee_credits.get(request['payee'], 0) + request['amount'])
            self.completed_count += 1
            if request['admitted_at'] > request['arrival_at']:
                self.delayed_completed_count += 1
            self.waits.append(now - request['payable_at'])
        self._drain_admission_queue(now)

    def run(self) -> dict:
        for request in self.trace['requests']:
            self._push(request['arrival_at'], 1, 'arrival', request['intent_id'])
        if self.scenario.fee_condition == 'dynamic_step':
            for fraction in (0.25, 0.75):
                self._push(fraction * self.horizon, 2,
                           'gas_multiplier_change', None)
        while self.heap:
            now, _, _, kind, payload = heapq.heappop(self.heap)
            if kind == 'arrival':
                self._enqueue_or_admit(self.requests[payload], now)
            elif kind == 'gas_multiplier_change':
                if self.policy_spec['kind'] == 'lsm':
                    self._evaluate_global(now)
            elif kind == 'confirmation':
                self._confirmation(payload, now)
            elif kind == 'policy_deadline':
                provider_id = payload
                if self.policy_spec['kind'] == 'lsm':
                    self._evaluate_global(now)
                elif self.policy_spec['kind'] != 'per_purchase':
                    self._evaluate_provider(provider_id, now)
            elif kind == 'interval_tick':
                if self.interval_scheduled.get(payload) == now:
                    self.interval_scheduled.pop(payload, None)
                    self._evaluate_provider(payload, now)
                    self._schedule_interval(payload, now)
            elif kind == 'admission_timeout':
                self._drain_admission_queue(now)
            else:
                raise AssertionError(f'Unknown event: {kind}')

        terminal = [request for request in self.requests.values()
                    if request['state'] in {'Settled', 'Rejected'}]
        accepted = [request for request in self.requests.values()
                    if request['state'] == 'Settled']
        if len(terminal) != len(self.requests) or self.outstanding != 0:
            unresolved = {request['intent_id']: request['state']
                          for request in self.requests.values()
                          if request['state'] not in {'Settled', 'Rejected'}}
            raise AssertionError(f'Simulation ended with unresolved requests: {unresolved}')
        amount_from_requests = sum(request['amount'] for request in accepted)
        amount_from_payees = sum(self.payee_credits.values())
        duplicate_settlements = sum(max(0, count - 1)
                                    for count in self.settlement_occurrences.values())
        missing_settlements = sum(
            (1 if request['state'] == 'Settled' else 0)
            != self.settlement_occurrences.get(request['intent_id'], 0)
            for request in self.requests.values())
        difference = max(abs(self.settled_amount - amount_from_requests),
                         abs(self.settled_amount - amount_from_payees),
                         max(0, self.settled_amount - self.session_cap))
        if self.peak_outstanding > self.scenario.admission_cap:
            raise AssertionError('Peak outstanding exceeded admission cap')
        return {
            'scenario': self.scenario.name,
            'regime': self.scenario.regime,
            'fee_condition': self.scenario.fee_condition,
            'cap_condition': self.scenario.cap_condition,
            'seed': self.trace['seed'], 'policy': self.policy_name,
            'policy_label': POLICY_LABELS[self.policy_name],
            'trace_sha256': self.trace['trace_sha256'],
            'request_count': len(self.requests),
            'settlement_transaction_count': self.transaction_count,
            'simulated_gas_total': self.gas_total,
            'simulated_gas_per_purchase': self.gas_total / len(self.requests),
            'simulated_fee_index': self.fee_index,
            'p50_settlement_wait_seconds': _percentile(self.waits, 0.50),
            'p95_settlement_wait_seconds': _percentile(self.waits, 0.95),
            'peak_outstanding_amount': self.peak_outstanding,
            'admission_cap': self.scenario.admission_cap,
            'completed_count': self.completed_count,
            'completed_rate': self.completed_count / len(self.requests),
            'delayed_completed_count': self.delayed_completed_count,
            'delayed_rate': (self.delayed_completed_count / self.completed_count
                             if self.completed_count else 0.0),
            'rejected_count': self.rejected_count,
            'rejected_rate': self.rejected_count / len(self.requests),
            'settled_amount': self.settled_amount,
            'session_cap': self.session_cap,
            'reconciliation_difference': difference,
            'duplicate_settlement_count': duplicate_settlements,
            'missing_settlement_count': missing_settlements,
            'terminal_request_count': len(terminal),
        }


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    position = percentile * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[lower]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def simulate(trace: dict, scenario: Scenario, policy_name: str,
             gas_model: M2GasCostModel, *, confirmation_delay: float = 2.0,
             max_admission_wait: float = 15.0) -> dict:
    if _canonical_hash(trace['requests']) != trace['trace_sha256']:
        raise ValueError('Trace changed after generation')
    return StrategySimulation(trace, scenario, policy_name, gas_model,
                              confirmation_delay=confirmation_delay,
                              max_admission_wait=max_admission_wait).run()


def experiment_configuration(gas_model: M2GasCostModel) -> dict:
    return {
        'version': 'v3-m5-paired-strategy-experiment-2',
        'purchase_count_per_trace': PURCHASES_PER_TRACE,
        'evaluation_seeds': list(EVALUATION_SEEDS),
        'trace_policy': {
            'steady': {'arrival_process': 'Poisson', 'rate_per_second': 2.0},
            'sparse': {'arrival_process': 'Poisson', 'rate_per_second': 0.15},
            'bursty': {'period_seconds': 60.0, 'high_rate_per_second': 5.0,
                       'high_duration_seconds': 20.0, 'low_rate_per_second': 0.1,
                       'low_duration_seconds': 40.0},
            'provider_mix': {'data': 0.5, 'compute': 0.5},
            'prices': {'data': 2, 'compute': 15},
            'payees': {'data': DATA_PAYEE, 'compute': COMPUTE_PAYEE},
            'successful_delivery_probability': 1.0,
            'random_streams': 'arrival seed; service selection seed + 1000003',
            'paired_trace_key': 'regime + seed; shared across fee/cap scenarios and all policies',
        },
        'simulation': {
            'confirmation_delay_seconds': 2.0,
            'maximum_admission_queue_wait_seconds': 15.0,
            'session_cap': 'sum of all trace purchase amounts; full trace is prefunded',
            'base_admission_cap': 300,
            'tight_admission_cap': 60,
            'gas_scenarios': {
                'constant': 1.0,
                'dynamic_step': [
                    {'trace_time_fraction': '[0.00, 0.25)', 'multiplier': 1.0},
                    {'trace_time_fraction': '[0.25, 0.75)', 'multiplier': 3.0},
                    {'trace_time_fraction': '[0.75, 1.00+)', 'multiplier': 1.0},
                ],
                'scheduler_wakeup_events': 'at each dynamic multiplier change',
            },
            'policy_hard_limits': {'maximum_count': 50, 'maximum_amount': 200,
                                   'maximum_payable_age_seconds': 13.0},
        },
        'policy_configuration': {
            'per_purchase': {'trigger': 'each payable purchase', 'gas_mode': 'individual'},
            'fixed_count': {'provider_scoped': True, 'target_count': 10,
                            'gas_mode': 'gross_batch'},
            'fixed_interval': {'provider_scoped': True, 'interval_seconds': 6.0,
                               'gas_mode': 'gross_batch'},
            'original_adaptive': {
                'provider_scoped': True, 'target_count': 10,
                'target_gas_per_purchase': 20_000,
                'measured_batch_gas_equivalent': 200_000,
                'ewma_alpha': 0.3, 'initial_arrival_rate_per_second': 2.0,
                'gas_mode': 'gross_batch',
            },
            'gross_batch': {'scheduler': 'M3 LSM-Adaptive', 'aggregation': False},
            'lsm_adaptive': asdict(LSMConfig()),
            'lsm_no_prediction': {'inherits': 'lsm_adaptive', 'predict_enabled': False},
            'lsm_no_liquidity': {'inherits': 'lsm_adaptive', 'liquidity_aware': False},
            'lsm_no_gas': {'inherits': 'lsm_adaptive', 'gas_aware': False},
        },
        'strategies': list(POLICY_NAMES),
        'gas_model': gas_model.metadata(),
        'metrics': {
            'completed_rate': 'Settled requests / 1000; all generated deliveries succeed',
            'delayed_rate': ('Completed requests admitted after their arrival / completed requests; '
                             'this subset also appears in completed_rate'),
            'rejected_rate': 'Admission queue expired at 15 seconds / 1000',
            'settlement_wait': 'Confirmation time minus payable/admission time; includes 2s confirmation',
            'simulated_gas': 'Model estimate based on M2 successful EVM receipts; never an EVM run result',
            'simulated_fee_index': 'Simulated Gas multiplied by external fee multiplier at submission',
            'reconciliation_difference': 'Maximum absolute mismatch among completed value and request/payee totals',
            'paired_interval': 'Student t 95% CI over seed-wise strategy minus LSM-Adaptive differences',
        },
        'analysis': {'confidence_level': 0.95, 'paired_seeds_per_regime': len(EVALUATION_SEEDS),
                     'student_t_critical_df_29': 2.045229642},
        'limitations': [
            'No external EVM is run for the large paired evaluation; Gas is simulated.',
            'Provider execution is immediate on admission and all delivery outcomes succeed.',
            'Dynamic fee multiplier is a controlled stress profile, not live network pricing.',
            'Two fixed payees represent Data and Compute; results depend on this aggregation mix.',
        ],
    }

