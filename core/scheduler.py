"""Deterministic settlement-policy decisions shared by live and simulated runs."""

from dataclasses import dataclass
import math
from typing import Literal


PolicyName = Literal["per_purchase", "fixed_count", "fixed_interval", "adaptive"]


@dataclass(frozen=True)
class PayableItem:
    intent_id: str
    provider_id: str
    amount: int
    payable_at: float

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
