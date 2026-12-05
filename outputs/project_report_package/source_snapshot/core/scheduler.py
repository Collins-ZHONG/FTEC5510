"""Deterministic settlement-policy decisions shared by live and simulated runs."""

from dataclasses import asdict, dataclass
import hashlib
import json
import math
from pathlib import Path
from typing import Literal

from eth_utils import is_address


PolicyName = Literal["per_purchase", "fixed_count", "fixed_interval", "adaptive"]


@dataclass(frozen=True)
class PayableItem:
    intent_id: str
    provider_id: str
    amount: int
    payable_at: float
    payee: str = ""

    def __post_init__(self):
        if not self.intent_id or not self.provider_id:
            raise ValueError("intent_id and provider_id are required")
        if type(self.amount) is not int or self.amount <= 0:
            raise ValueError("amount must be a positive integer")


@dataclass(frozen=True)
class PolicyConfig:
    target_batch_size: int = 10
    interval_seconds: float = 6.0
    max_wait_seconds: float = 15.0
    confirmation_allowance_seconds: float = 2.0
    max_batch_amount: int = 200
    measured_batch_gas: int = 50_000
    target_gas_per_purchase: int = 5_000
    ewma_alpha: float = 0.3
    initial_arrival_rate: float = 1.0

    def __post_init__(self):
        if self.target_batch_size <= 0 or self.max_batch_amount <= 0:
            raise ValueError("batch size and amount limits must be positive")
        if self.interval_seconds <= 0 or self.max_wait_seconds <= 0:
            raise ValueError("time limits must be positive")
        if not 0 <= self.confirmation_allowance_seconds < self.max_wait_seconds:
            raise ValueError("confirmation allowance must be below max wait")
        if self.measured_batch_gas <= 0 or self.target_gas_per_purchase <= 0:
            raise ValueError("Gas calibration values must be positive")
        if not 0 < self.ewma_alpha <= 1 or self.initial_arrival_rate <= 0:
            raise ValueError("invalid EWMA configuration")

    @property
    def adaptive_target_size(self) -> int:
        return max(1, math.ceil(self.measured_batch_gas / self.target_gas_per_purchase))

    @property
    def submission_wait_seconds(self) -> float:
        return self.max_wait_seconds - self.confirmation_allowance_seconds


@dataclass(frozen=True)
class SubmissionDecision:
    submit: bool
    reason: str


class SettlementPolicy:
    def __init__(self, config: PolicyConfig | None = None):
        self.config = config or PolicyConfig()

    def on_payable(self, item: PayableItem) -> None:
        """Observe an arrival; stateful policies override this hook."""

    def decide(self, queue: tuple[PayableItem, ...] | list[PayableItem], now: float) -> SubmissionDecision:
        items = tuple(queue)
        if not items:
            return SubmissionDecision(False, "EMPTY")
        if any(item.provider_id != items[0].provider_id for item in items):
            raise ValueError("each settlement queue must contain one provider")
        if now < max(item.payable_at for item in items):
            raise ValueError("cannot schedule a payable item before its arrival")

        total = sum(item.amount for item in items)
        if total >= self.config.max_batch_amount:
            return SubmissionDecision(True, "AMOUNT_TRIGGER")
        deadline = min(item.payable_at for item in items) + self.config.submission_wait_seconds
        if now >= deadline:
            return SubmissionDecision(True, "AGE_DEADLINE_TRIGGER")
        return self._normal_decision(items, total, now, deadline)

    def _normal_decision(
        self,
        items: tuple[PayableItem, ...],
        total: int,
        now: float,
        deadline: float,
    ) -> SubmissionDecision:
        raise NotImplementedError


class PerPurchasePolicy(SettlementPolicy):
    def _normal_decision(self, items, total, now, deadline):
        return SubmissionDecision(True, "PER_PURCHASE")


class FixedCountPolicy(SettlementPolicy):
    def _normal_decision(self, items, total, now, deadline):
        if len(items) >= self.config.target_batch_size:
            return SubmissionDecision(True, "TARGET_SIZE_REACHED")
        return SubmissionDecision(False, "WAIT_FOR_COUNT")


class FixedIntervalPolicy(SettlementPolicy):
    def _normal_decision(self, items, total, now, deadline):
        oldest = min(item.payable_at for item in items)
        next_boundary = (math.floor(oldest / self.config.interval_seconds) + 1) * self.config.interval_seconds
        if now >= next_boundary:
            return SubmissionDecision(True, "INTERVAL_TICK")
        return SubmissionDecision(False, "WAIT_FOR_INTERVAL")


class AdaptivePolicy(SettlementPolicy):
    def __init__(self, config: PolicyConfig | None = None):
        super().__init__(config)
        self._last_arrival: float | None = None
        self._arrival_rate = self.config.initial_arrival_rate

    @property
    def estimated_arrival_rate(self) -> float:
        return self._arrival_rate

    def on_payable(self, item: PayableItem) -> None:
        if self._last_arrival is not None:
            if item.payable_at < self._last_arrival:
                raise ValueError("payable arrivals must be observed in time order")
            interval = max(item.payable_at - self._last_arrival, 0.001)
            observed_rate = 1.0 / interval
            alpha = self.config.ewma_alpha
            self._arrival_rate = alpha * observed_rate + (1 - alpha) * self._arrival_rate
        self._last_arrival = item.payable_at

    def _normal_decision(self, items, total, now, deadline):
        target = self.config.adaptive_target_size
        if len(items) >= target:
            return SubmissionDecision(True, "TARGET_SIZE_REACHED")

        remaining = max(0.0, deadline - now)
        missing = target - len(items)
        idle = max(0.0, now - (self._last_arrival if self._last_arrival is not None else now))
        effective_rate = self._arrival_rate
        if idle > 1.0:
            effective_rate = min(effective_rate, 1.0 / idle)
        if effective_rate * remaining < missing:
            return SubmissionDecision(True, "PREDICTED_SHORTFALL_FLUSH")
        return SubmissionDecision(False, "WAIT_FOR_ARRIVALS")


def create_policy(name: PolicyName, config: PolicyConfig | None = None) -> SettlementPolicy:
    policies: dict[str, type[SettlementPolicy]] = {
        "per_purchase": PerPurchasePolicy,
        "fixed_count": FixedCountPolicy,
        "fixed_interval": FixedIntervalPolicy,
        "adaptive": AdaptivePolicy,
    }
    try:
        return policies[name](config)
    except KeyError as exc:
        raise ValueError(f"unknown settlement policy: {name}") from exc


@dataclass(frozen=True)
class GasCalibration:
    """Measured aggregated settlement Gas indexed by number of chain payees."""

    gas_by_payee_count: tuple[tuple[int, int], ...]
    contract_source_sha256: str
    calibration_file_sha256: str = ""

    def __post_init__(self):
        counts = [count for count, _ in self.gas_by_payee_count]
        if (not counts or counts != sorted(set(counts)) or counts[0] != 1
                or any(type(count) is not int or count <= 0 or type(gas) is not int
                       or gas <= 0 for count, gas in self.gas_by_payee_count)):
            raise ValueError("Invalid payee Gas calibration")

    @classmethod
    def from_m2_file(cls, path: str | Path) -> "GasCalibration":
        raw = Path(path).read_bytes()
        data = json.loads(raw.decode("utf-8"))
        if data.get("backend") != "EthereumTesterProvider/Py-EVM":
            raise ValueError("M2 calibration must contain local EVM measurements")
        measured: dict[int, int] = {}
        for case in data["cases"]:
            count = case["payee_count"]
            gas = case["modes"]["payee_aggregated"]["settlement_gas_total"]
            if type(count) is not int or count <= 0 or type(gas) is not int or gas <= 0:
                raise ValueError("Invalid M2 Gas case")
            measured[count] = max(gas, measured.get(count, 0))
        if not measured or 1 not in measured:
            raise ValueError("M2 calibration needs at least one one-payee case")
        return cls(tuple(sorted(measured.items())), data["contract_source_sha256"],
                   hashlib.sha256(raw).hexdigest())

    def estimate(self, payee_count: int) -> int:
        if payee_count <= 0:
            raise ValueError("payee_count must be positive")
        for count, gas in self.gas_by_payee_count:
            if count >= payee_count:
                return gas
        if len(self.gas_by_payee_count) == 1:
            raise ValueError("Calibration does not cover this payee count")
        (before_count, before_gas), (last_count, last_gas) = self.gas_by_payee_count[-2:]
        marginal = math.ceil((last_gas - before_gas) / (last_count - before_count))
        return last_gas + max(0, marginal) * (payee_count - last_count)


@dataclass(frozen=True)
class LSMConfig:
    target_batch_size: int = 10
    max_batch_count: int = 50
    max_batch_amount: int = 200
    max_wait_seconds: float = 15.0
    confirmation_allowance_seconds: float = 2.0
    liquidity_threshold: float = 0.8
    target_gas_per_purchase: int = 20_000
    ewma_alpha: float = 0.3
    initial_arrival_rate: float = 2.0
    predict_enabled: bool = True
    liquidity_aware: bool = True
    gas_aware: bool = True

    def __post_init__(self):
        if (type(self.target_batch_size) is not int or type(self.max_batch_count) is not int
                or self.target_batch_size <= 0 or self.max_batch_count < self.target_batch_size
                or type(self.max_batch_amount) is not int or self.max_batch_amount <= 0
                or type(self.target_gas_per_purchase) is not int
                or self.target_gas_per_purchase <= 0):
            raise ValueError("Invalid batch or Gas limits")
        if (not math.isfinite(self.max_wait_seconds) or self.max_wait_seconds <= 0
                or not math.isfinite(self.confirmation_allowance_seconds)
                or not 0 <= self.confirmation_allowance_seconds < self.max_wait_seconds
                or not math.isfinite(self.liquidity_threshold)
                or not 0 < self.liquidity_threshold <= 1
                or not math.isfinite(self.ewma_alpha) or not 0 < self.ewma_alpha <= 1
                or not math.isfinite(self.initial_arrival_rate)
                or self.initial_arrival_rate <= 0):
            raise ValueError("Invalid timing, liquidity, or EWMA configuration")
        if any(type(flag) is not bool for flag in
               (self.predict_enabled, self.liquidity_aware, self.gas_aware)):
            raise ValueError("Ablation switches must be booleans")


@dataclass(frozen=True)
class LSMDecision:
    submit: bool
    reason: str
    target_count: int
    selected_ids: tuple[str, ...]
    snapshot: dict

    @property
    def actual_count(self) -> int:
        return len(self.selected_ids)


class LSMAdaptivePolicy:
    """Global-session decision over all providers; M2 validates selected payables."""

    def __init__(self, calibration: GasCalibration, config: LSMConfig | None = None):
        self.calibration = calibration
        self.config = config or LSMConfig()
        self._arrival_rate = self.config.initial_arrival_rate
        self._last_arrival: float | None = None
        self._observed_ids: set[str] = set()
        self._mandate_id: str | None = None

    def bind_mandate(self, mandate_id: str) -> None:
        if not mandate_id:
            raise ValueError("mandate_id is required")
        if self._mandate_id is None:
            self._mandate_id = mandate_id
        elif self._mandate_id != mandate_id:
            raise ValueError("One LSM policy instance must serve one mandate")

    @property
    def estimated_arrival_rate(self) -> float:
        return self._arrival_rate

    def on_payable(self, item: PayableItem) -> None:
        if item.intent_id in self._observed_ids:
            return
        if not math.isfinite(item.payable_at):
            raise ValueError("payable_at must be finite")
        if self._last_arrival is not None:
            if item.payable_at < self._last_arrival:
                raise ValueError("payable arrivals must be observed in time order")
            interval = max(item.payable_at - self._last_arrival, 0.001)
            observed_rate = 1.0 / interval
            alpha = self.config.ewma_alpha
            self._arrival_rate = alpha * observed_rate + (1 - alpha) * self._arrival_rate
        self._last_arrival = item.payable_at
        self._observed_ids.add(item.intent_id)

    def decide(self, queue: tuple[PayableItem, ...] | list[PayableItem], *, now: float,
               outstanding_amount: int, admission_cap: int,
               gas_multiplier: float = 1.0) -> LSMDecision:
        if (not math.isfinite(now) or type(outstanding_amount) is not int
                or type(admission_cap) is not int or admission_cap <= 0
                or not 0 <= outstanding_amount <= admission_cap
                or not math.isfinite(gas_multiplier) or gas_multiplier <= 0):
            raise ValueError("Invalid scheduler snapshot")
        items = sorted(queue, key=lambda item: (item.payable_at, item.intent_id))
        if (len({item.intent_id for item in items}) != len(items)
                or any(not is_address(item.payee) or item.amount > self.config.max_batch_amount
                       or not math.isfinite(item.payable_at) or item.payable_at > now
                       for item in items)):
            raise ValueError("Invalid or duplicate payable item")
        pressure = outstanding_amount / admission_cap
        snapshot = {
            "now": now, "queue_count": len(items),
            "queue_amount": sum(item.amount for item in items),
            "outstanding_amount": outstanding_amount, "admission_cap": admission_cap,
            "occupancy_ratio": pressure, "ewma_arrival_rate": self._arrival_rate,
            "gas_multiplier": gas_multiplier,
            "predict_enabled": self.config.predict_enabled,
            "liquidity_aware": self.config.liquidity_aware,
            "gas_aware": self.config.gas_aware,
            "max_batch_count": self.config.max_batch_count,
            "max_batch_amount": self.config.max_batch_amount,
            "config": asdict(self.config),
            "gas_calibration_source_sha256": self.calibration.contract_source_sha256,
            "gas_calibration_file_sha256": self.calibration.calibration_file_sha256,
        }
        if not items:
            return LSMDecision(False, "NO_PAYABLE", 0, (), snapshot)
        chosen = []
        amount = 0
        for item in items:
            if len(chosen) >= self.config.max_batch_count or amount + item.amount > self.config.max_batch_amount:
                break
            chosen.append(item)
            amount += item.amount
        payee_count = len({item.payee.lower() for item in chosen})
        estimated_gas = self.calibration.estimate(payee_count)
        effective_multiplier = gas_multiplier if self.config.gas_aware else 1.0
        normal_target = min(self.config.max_batch_count, max(
            self.config.target_batch_size,
            math.ceil(estimated_gas / self.config.target_gas_per_purchase)))
        scaled_cost = estimated_gas * effective_multiplier / self.config.target_gas_per_purchase
        target = (self.config.max_batch_count if not math.isfinite(scaled_cost) else
                  min(self.config.max_batch_count, max(
                      self.config.target_batch_size, math.ceil(scaled_cost))))
        deadline = chosen[0].payable_at + self.config.max_wait_seconds - self.config.confirmation_allowance_seconds
        idle = max(0.0, now - self._last_arrival) if self._last_arrival is not None else 0.0
        effective_rate = self._arrival_rate
        if idle > 1.0:
            effective_rate = min(effective_rate, 1.0 / idle)
        snapshot.update({
            "candidate_count": len(chosen), "candidate_amount": amount,
            "payee_count": payee_count, "estimated_settlement_gas": estimated_gas,
            "effective_gas_multiplier": effective_multiplier,
            "effective_arrival_rate": effective_rate,
            "earliest_submission_deadline": deadline,
            "next_wakeup_at": deadline,
            "normal_target_count": normal_target,
            "queue": [{"intent_id": item.intent_id, "provider_id": item.provider_id,
                       "payee": item.payee, "amount": item.amount,
                       "payable_at": item.payable_at} for item in items],
            "target_count": target,
        })
        reason = "WAIT_FOR_ARRIVALS"
        selected = ()
        if self.config.liquidity_aware and pressure >= self.config.liquidity_threshold:
            reason = "LIQUIDITY_PRESSURE"
            selected = tuple(item.intent_id for item in chosen)
        elif len(items) >= self.config.max_batch_count:
            reason = "COUNT_LIMIT"
            selected = tuple(item.intent_id for item in chosen)
        elif len(chosen) < len(items) or amount >= self.config.max_batch_amount:
            reason = "AMOUNT_LIMIT"
            selected = tuple(item.intent_id for item in chosen)
        elif now >= deadline:
            reason = "AGE_DEADLINE_TRIGGER"
            selected = tuple(item.intent_id for item in chosen)
        elif len(chosen) >= target:
            reason = "TARGET_SIZE_REACHED"
            selected = tuple(item.intent_id for item in chosen[:target])
        elif (self.config.predict_enabled
              and effective_rate * max(0.0, deadline - now)
              < max(0, normal_target - len(chosen))):
            reason = "PREDICTED_SHORTFALL_FLUSH"
            selected = tuple(item.intent_id for item in chosen)
        if selected:
            snapshot["next_wakeup_at"] = now
        return LSMDecision(bool(selected), reason, target, selected, snapshot)
