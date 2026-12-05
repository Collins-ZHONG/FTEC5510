import pytest

from core.scheduler import (
    AdaptivePolicy,
    FixedCountPolicy,
    FixedIntervalPolicy,
    PayableItem,
    PerPurchasePolicy,
    PolicyConfig,
)


@pytest.fixture
def config():
    return PolicyConfig(
        target_batch_size=3,
        interval_seconds=6,
        max_wait_seconds=15,
        confirmation_allowance_seconds=2,
        max_batch_amount=200,
        measured_batch_gas=40_000,
        target_gas_per_purchase=10_000,
    )


def item(number, at, *, provider="provider-a", amount=2):
    return PayableItem(f"i-{number}", provider, amount, at)


def test_per_purchase_policy_flushes_each_payable(config):
    decision = PerPurchasePolicy(config).decide([item(1, 1)], now=1)
    assert (decision.submit, decision.reason) == (True, "PER_PURCHASE")


def test_fixed_count_policy_observes_count_and_safety_triggers(config):
    policy = FixedCountPolicy(config)
    assert not policy.decide([item(1, 0), item(2, 1)], now=2).submit
    assert policy.decide([item(1, 0), item(2, 1), item(3, 2)], now=2).reason == "TARGET_SIZE_REACHED"
    assert policy.decide([item(1, 0, amount=200)], now=0).reason == "AMOUNT_TRIGGER"
    assert policy.decide([item(1, 0)], now=13).reason == "AGE_DEADLINE_TRIGGER"


def test_fixed_interval_policy_flushes_at_next_shared_boundary(config):
    policy = FixedIntervalPolicy(config)
    queue = [item(1, 1), item(2, 5)]
    assert policy.decide(queue, now=5.9).reason == "WAIT_FOR_INTERVAL"
    assert policy.decide(queue, now=6).reason == "INTERVAL_TICK"


def test_adaptive_policy_waits_when_target_is_likely_then_flushes_in_quiet_period(config):
    policy = AdaptivePolicy(config)
    first, second = item(1, 0), item(2, 1)
    policy.on_payable(first)
    policy.on_payable(second)
    queue = [first, second]

    assert policy.decide(queue, now=2).reason == "WAIT_FOR_ARRIVALS"
    assert policy.decide(queue, now=9).reason == "PREDICTED_SHORTFALL_FLUSH"
    assert policy.decide(queue, now=13).reason == "AGE_DEADLINE_TRIGGER"


def test_policy_queue_must_be_provider_scoped(config):
    with pytest.raises(ValueError, match="one provider"):
        FixedCountPolicy(config).decide(
            [item(1, 0), item(2, 1, provider="provider-b")], now=1
        )
