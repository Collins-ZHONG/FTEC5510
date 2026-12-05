"""Gateway orchestration from an M3 decision to an M2 settlement window."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass

from core.crypto import digest_json
from core.ledger_db import LedgerDB
from core.scheduler import LSMAdaptivePolicy, LSMDecision
from contracts.recovery_client import WindowChainClient
from core.recovery import recover_window


@dataclass(frozen=True)
class SchedulerTick:
    decision: LSMDecision
    decision_id: int
    window_id: str | None
    status: str | None

    @property
    def next_wakeup_at(self) -> float | None:
        return self.decision.snapshot.get('next_wakeup_at')


def run_scheduler_tick(db: LedgerDB, policy: LSMAdaptivePolicy, mandate_id: str,
                       *, now: float, gas_multiplier: float,
                       submit_window: Callable[[dict], Mapping] | None = None,
                       chain_client: WindowChainClient | None = None) -> SchedulerTick:
    """Select globally; M2 revalidates selected intents under its write lock."""
    if submit_window is not None and chain_client is not None:
        raise ValueError('Choose one settlement transport')
    policy.bind_mandate(mandate_id)
    state = db.get_scheduler_snapshot(mandate_id)
    for item in state['queue']:
        policy.on_payable(item)
    decision = policy.decide(
        state['queue'], now=now, outstanding_amount=state['outstanding_amount'],
        admission_cap=state['admission_cap'], gas_multiplier=gas_multiplier,
    )
    if not decision.submit:
        log = db.log_scheduler_decision(mandate_id, decision)
        return SchedulerTick(decision, log['decision_id'], None, None)
    window_id = 'lsm-' + digest_json({
        'mandate_id': mandate_id, 'intent_ids': sorted(decision.selected_ids),
    })[2:34]
    window = db.create_settlement_window(
        mandate_id, window_id, decision.selected_ids, now=now)
    log = db.log_scheduler_decision(mandate_id, decision, window_id=window_id)
    if chain_client is not None:
        recovered = recover_window(db, chain_client, window_id, now=int(now))
        return SchedulerTick(decision, log['decision_id'], window_id, recovered.status)
    if submit_window is None:
        return SchedulerTick(decision, log['decision_id'], window_id, window['status'])
    receipt = submit_window(window)
    db.mark_window_submitted(window_id, receipt, now=now)
    settled = db.mark_window_settled(window_id, receipt['transaction_hash'], now=now)
    return SchedulerTick(decision, log['decision_id'], window_id, settled['status'])
