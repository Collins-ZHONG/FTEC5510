"""M4 fixed fault injections and restart-safe budget checks."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3

from eth_account import Account
import pytest
from web3 import Web3

from contracts.evm_client import compile_contract, deploy_ledger, fund_account, transact, transact_signed
from contracts.recovery_client import WindowChainClient
from core.crypto import digest_json, sign_record
from core.ledger_db import LedgerDB, OutstandingCapExceeded, PolicyRejected
from core.models import AuthorizationMandate, GatewayAcceptance, PaymentIntent
from core.recovery import recover_all, recover_delivery, recover_window
from services.mock_services import ServiceDeliveryFailed, ServiceSpec, SignedMockServiceRegistry


@pytest.fixture(scope='module')
def compiled():
    return compile_contract()


class Scenario:
    def __init__(self, root: Path, compiled: dict, *, credit: int = 10,
                 gas_funded: bool = True):
        root.mkdir(parents=True, exist_ok=True)
        self.db_path = root / 'gateway.db'
        self.provider_path = root / 'provider.db'
        self.db = LedgerDB(self.db_path)
        self.db.initialize()
        self.intent_ids = []
        self.window_ids = []
        self.owner, self.agent, self.gateway, self.signer, self.payee = (
            Account.create() for _ in range(5))
        self.provider = SignedMockServiceRegistry(
            {'data': ServiceSpec('data', 'Data', 2, self.payee.address)},
            provider_ids={'data': 'provider-data'},
            provider_keys={'data': self.signer.key},
            trusted_gateway=self.gateway.address, db_path=self.provider_path)
        self.mandate_id = 'm4-session'
        mandate = AuthorizationMandate(
            mandate_id=self.mandate_id, owner=self.owner.address,
            agent=self.agent.address, session_cap=10, max_per_tx=2,
            allowed_endpoints=('data',), expires_at=1000)
        mandate = mandate.model_copy(update={'signature': sign_record(mandate, self.owner.key)})
        self.db.register_mandate(
            mandate, trusted_owner=self.owner.address,
            endpoint_payees=self.provider.endpoint_payees(),
            endpoint_providers=self.provider.endpoint_providers(),
            trusted_gateway=self.gateway.address, admission_cap=4)
        self.web3, self.contract, _ = deploy_ledger(compiled)
        self.admin = self.web3.eth.accounts[0]
        fund_account(self.web3, self.admin, self.owner.address)
        if gas_funded:
            fund_account(self.web3, self.admin, self.gateway.address)
        self.credited = credit
        if credit:
            transact(self.web3, self.contract.functions.credit(self.owner.address, credit), self.admin)
        self.session_id = Web3.keccak(text=self.mandate_id)
        transact_signed(self.web3, self.contract.functions.createSession(
            self.session_id, self.gateway.address, 10), self.owner)
        self.chain = WindowChainClient(self.web3, self.contract, self.gateway)

    def prepare_purchase(self, index: int):
        params = {'index': index}
        quote = self.provider.quote('data', params, quote_id=f'q-{index}', expires_at=500)
        intent = PaymentIntent(
            intent_id=f'i-{index}', mandate_id=self.mandate_id, endpoint='data',
            payee=self.payee.address, amount=2, nonce=f'n-{index}',
            idempotency_key=f'key-{index}', quote_id=quote.quote_id,
            param_hash=quote.param_hash)
        intent = intent.model_copy(update={'signature': sign_record(intent, self.agent.key)})
        return quote, intent, params

    def reserve(self, index: int):
        quote, intent, params = self.prepare_purchase(index)
        self.db.admit_and_reserve(intent, quote=quote, now=100)
        self.intent_ids.append(intent.intent_id)
        acceptance = GatewayAcceptance(
            acceptance_id=f'a-{index}', intent_id=intent.intent_id,
            mandate_id=self.mandate_id, provider_id=quote.provider_id,
            reserved_amount=2,
            intent_digest=digest_json(intent.model_dump(mode='json')),
            quote_digest=digest_json(quote.model_dump(mode='json')), issued_at=110)
        acceptance = acceptance.model_copy(update={
            'signature': sign_record(acceptance, self.gateway.key)})
        self.db.record_acceptance(acceptance)
        return quote, intent, acceptance, params

    def deliver(self, index: int):
        quote, intent, acceptance, params = self.reserve(index)
        receipt, result = self.provider.execute_signed(
            intent, quote, acceptance, request_params=params, completed_at=120)
        self.db.record_verified_receipt(receipt, result, now=130)
        return intent.intent_id

    def window(self, window_id: str, *intent_ids: str):
        window = self.db.create_settlement_window(
            self.mandate_id, window_id, intent_ids, now=140)
        self.window_ids.append(window_id)
        return window

    def restart(self):
        self.db = LedgerDB(self.db_path)
        self.db.initialize()
        self.provider = SignedMockServiceRegistry(
            self.provider.specs, provider_ids=self.provider.provider_ids,
            provider_keys=self.provider.provider_keys,
            trusted_gateway=self.gateway.address, db_path=self.provider_path)
        self.chain = WindowChainClient(self.web3, self.contract, self.gateway)

    def accounting(self):
        summary = self.db.get_mandate_summary(self.mandate_id)
        amounts = summary['state_amounts']
        owner_debit = self.credited - self.contract.functions.balances(self.owner.address).call()
        provider_credit = self.contract.functions.balances(self.payee.address).call()
        spent = self.contract.functions.sessions(self.session_id).call()[3]
        return {
            'settled': summary['settled_amount'],
            'cancelled': amounts.get('Cancelled', 0),
            'result_unknown': sum(amounts.get(state, 0) for state in
                                  ('DeliveryUncertain', 'Batched', 'Submitted')),
            'outstanding': summary['outstanding_amount'],
            'admission_cap': summary['admission_cap'],
            'owner_debit': owner_debit, 'onchain_spent': spent,
            'provider_credit': provider_credit,
            'four_party_difference': max(abs(summary['settled_amount'] - value)
                                         for value in (owner_debit, spent, provider_credit)),
        }


def record_case(case: str, scenario: Scenario, expected: str, **extra):
    directory = os.environ.get('M4_EVIDENCE_DIR')
    if directory:
        path = Path(directory)
        path.mkdir(parents=True, exist_ok=True)
        windows = []
        for window_id in scenario.window_ids:
            window = scenario.db.get_settlement_window(window_id)
            raw = (json.loads(Web3.to_json(scenario.web3.eth.get_transaction_receipt(
                window['tx_hash']))) if window['tx_hash'] else None)
            windows.append({'window': window,
                            'attempts': scenario.db.get_window_attempts(window_id),
                            'raw_chain_receipt': raw})
        payments = [{'payment': scenario.db.get_payment(intent_id),
                     'evidence': scenario.db.get_payment_evidence(intent_id),
                     'events': scenario.db.get_payment_events(intent_id)}
                    for intent_id in scenario.intent_ids]
        (path / f'{case}.json').write_text(json.dumps({
            'case': case, 'expected': expected,
            'chain_id': scenario.web3.eth.chain_id,
            'contract_address': scenario.contract.address,
            'accounting': scenario.accounting(),
            'recovery_events': scenario.db.get_recovery_events(),
            'payments': payments, 'windows': windows,
            **extra,
        }, indent=2), encoding='utf-8')


def test_f01_timeout_after_provider_execution(tmp_path, compiled):
    s = Scenario(tmp_path / 'f01', compiled)
    quote, intent, acceptance, params = s.reserve(1)
    with pytest.raises(ServiceDeliveryFailed, match='response lost'):
        s.provider.execute_signed(intent, quote, acceptance, request_params=params,
                                  completed_at=120, lose_response=True)
    s.db.mark_delivery_uncertain(intent.intent_id, 'Timeout', now=121)
    s.restart()
    assert recover_all(s.db, s.provider, s.chain, now=130)[0].status == 'Payable'
    s.window('w-01', intent.intent_id)
    assert recover_all(s.db, s.provider, s.chain, now=150)[0].status == 'Settled'
    assert recover_all(s.db, s.provider, s.chain, now=151) == []
    assert s.accounting()['four_party_difference'] == 0
    record_case('F-01', s, 'Timeout resolves from signed provider status; one debit')


def test_f02_http_500_keeps_unknown_amount_reserved(tmp_path, compiled):
    s = Scenario(tmp_path / 'f02', compiled)
    _, intent, _, _ = s.reserve(1)
    s.db.mark_delivery_uncertain(intent.intent_id, 'HTTP 500', now=121)

    class FailingProvider:
        def get_status(self, _intent_id):
            raise RuntimeError('HTTP 500')

    assert recover_all(s.db, FailingProvider(), s.chain, now=130)[0].status == 'Error'
    s.restart()
    assert recover_all(s.db, s.provider, s.chain, now=131)[0].status == 'DeliveryUncertain'
    assert s.accounting()['result_unknown'] == 2
    assert s.accounting()['outstanding'] == 2
    record_case('F-02', s, 'HTTP 500 and missing terminal status retain reservation')


def test_f03_forged_receipt_does_not_advance_payment(tmp_path, compiled):
    s = Scenario(tmp_path / 'f03', compiled)
    quote, intent, acceptance, params = s.reserve(1)
    s.db.mark_delivery_uncertain(intent.intent_id, 'Response pending', now=121)
    receipt, payload = s.provider.execute_signed(
        intent, quote, acceptance, request_params=params, completed_at=120)
    forged = receipt.model_copy(update={'signature': sign_record(receipt, Account.create().key)})
    with pytest.raises(PolicyRejected, match='INVALID_RECEIPT'):
        s.db.record_verified_receipt(forged, payload, now=130)
    assert s.accounting()['result_unknown'] == 2
    assert recover_delivery(s.db, s.provider, intent.intent_id, now=131).status == 'Payable'
    record_case('F-03', s, 'Forged signature rejected; authentic terminal status accepted')


def test_f04_restart_after_provider_and_chain_execution(tmp_path, compiled):
    s = Scenario(tmp_path / 'f04', compiled)
    quote, intent, acceptance, params = s.reserve(1)
    s.provider.execute_signed(intent, quote, acceptance, request_params=params,
                              completed_at=120)
    assert s.db.get_payment(intent.intent_id)['state'] == 'Reserved'
    s.restart()
    assert recover_all(s.db, s.provider, s.chain, now=130)[0].status == 'Payable'
    window = s.window('w-04', intent.intent_id)
    signed = s.chain.prepare(window)
    attempt = s.db.record_window_attempt('w-04', signed, now=140)
    s.chain.broadcast(attempt)
    fake_receipt = {
        'status': 1, 'transaction_hash': signed['tx_hash'],
        'session_id': Web3.to_hex(s.session_id),
        'batch_id': Web3.to_hex(Web3.keccak(text='w-04')),
        'total': 2, 'payments': [{'payee': s.payee.address, 'amount': 2}],
    }
    with pytest.raises(PolicyRejected, match='UNVERIFIED_CHAIN_ATTEMPT'):
        s.db.mark_window_submitted('w-04', fake_receipt, now=141)
    s.restart()
    assert recover_all(s.db, s.provider, s.chain, now=150)[0].status == 'Settled'
    assert s.db.get_window_attempts('w-04')[0]['status'] == 'Confirmed'
    assert s.accounting()['four_party_difference'] == 0
    record_case('F-04', s, 'Restart finds persisted provider result and chain event',
                tx_hash=signed['tx_hash'])


def test_reserved_after_gateway_crash_recovers_from_persisted_provider_status(tmp_path, compiled):
    s = Scenario(tmp_path / 'reserved-crash', compiled)
    quote, intent, acceptance, params = s.reserve(1)
    s.provider.execute_signed(intent, quote, acceptance, request_params=params,
                              completed_at=120)
    assert s.db.get_payment(intent.intent_id)['state'] == 'Reserved'
    assert [item['intent_id'] for item in s.db.list_recovery_candidates()['deliveries']] == [
        intent.intent_id]

    s.restart()
    recovered = recover_all(s.db, s.provider, s.chain, now=130)
    assert [(item.record_key, item.status) for item in recovered] == [
        (f'delivery:{intent.intent_id}', 'Payable')]
    assert s.db.get_payment(intent.intent_id)['state'] == 'Payable'
    assert recover_all(s.db, s.provider, s.chain, now=131) == []

    s.window('reserved-crash-window', intent.intent_id)
    assert recover_all(s.db, s.provider, s.chain, now=150)[0].status == 'Settled'
    assert recover_all(s.db, s.provider, s.chain, now=151) == []
    assert s.accounting()['settled'] == 2
    assert s.accounting()['four_party_difference'] == 0
    record_case('reserved-crash', s,
                'Reserved payment with persisted acceptance and Provider result recovers once')


def test_reserved_with_acceptance_keeps_budget_if_provider_has_no_status_or_errors(
        tmp_path, compiled):
    s = Scenario(tmp_path / 'reserved-unknown', compiled)
    _, intent, _, _ = s.reserve(1)

    class FailingProvider:
        def get_status(self, _intent_id):
            raise RuntimeError('HTTP 500')

    s.restart()
    assert recover_all(s.db, FailingProvider(), s.chain, now=130)[0].status == 'Error'
    assert recover_all(s.db, s.provider, s.chain, now=131)[0].status == 'Reserved'
    assert s.db.get_payment(intent.intent_id)['state'] == 'Reserved'
    assert s.accounting()['outstanding'] == 2
    assert s.accounting()['owner_debit'] == 0
    record_case('reserved-unknown', s,
                'Accepted Reserved payment remains budget locked while status is unknown')


def test_reserved_without_acceptance_is_not_delivery_recovery_candidate(tmp_path, compiled):
    s = Scenario(tmp_path / 'not-dispatched', compiled)
    quote, intent, _ = s.prepare_purchase(1)
    s.db.admit_and_reserve(intent, quote=quote, now=100)
    assert s.db.list_recovery_candidates()['deliveries'] == []
    assert recover_all(s.db, s.provider, s.chain, now=130) == []
    assert s.db.get_payment(intent.intent_id)['state'] == 'Reserved'


def test_f05_gas_and_owner_balance_shortage(tmp_path, compiled):
    gas = Scenario(tmp_path / 'f05-gas', compiled, gas_funded=False)
    intent_id = gas.deliver(1)
    gas.window('w-05-gas', intent_id)
    assert recover_window(gas.db, gas.chain, 'w-05-gas', now=150).status == 'Unknown'
    assert gas.db.get_window_attempts('w-05-gas')[0]['status'] == 'Prepared'
    assert gas.accounting()['result_unknown'] == 2
    fund_account(gas.web3, gas.admin, gas.gateway.address)
    gas.restart()
    assert recover_window(gas.db, gas.chain, 'w-05-gas', now=151).status == 'Settled'
    assert gas.accounting()['four_party_difference'] == 0

    balance = Scenario(tmp_path / 'f05-balance', compiled, credit=1)
    intent_id = balance.deliver(1)
    balance.window('w-05-balance', intent_id)
    assert recover_window(balance.db, balance.chain, 'w-05-balance', now=150).status == 'Blocked'
    assert balance.db.get_window_attempts('w-05-balance') == []
    assert balance.accounting()['result_unknown'] == 2
    transact(balance.web3, balance.contract.functions.credit(balance.owner.address, 1),
             balance.admin)
    balance.credited += 1
    assert recover_window(balance.db, balance.chain, 'w-05-balance', now=151).status == 'Settled'
    record_case('F-05', gas, 'Insufficient gas keeps signed attempt; retry same hash settles',
                balance_shortage=balance.accounting())


def test_f06_duplicate_recovery_and_changed_window_id_limit(tmp_path, compiled):
    s = Scenario(tmp_path / 'f06', compiled)
    intent_id = s.deliver(1)
    s.window('w-06', intent_id)
    assert recover_window(s.db, s.chain, 'w-06', now=150).status == 'Settled'
    first = s.accounting()
    assert recover_window(s.db, s.chain, 'w-06', now=151).status == 'Settled'
    assert s.accounting() == first
    with pytest.raises(PolicyRejected, match='ALREADY_BATCHED'):
        s.window('different-window', intent_id)
    assert first['four_party_difference'] == 0
    record_case('F-06', s, 'Same ID is idempotent; SQLite rejects rebatching')
    # A compromised Gateway can use another batch ID directly while under the cap.
    receipt = transact_signed(s.web3, s.contract.functions.settleBatch(
        s.session_id, Web3.keccak(text='changed-id-attack'),
        [s.payee.address], [2]), s.gateway)
    assert receipt.status == 1
    assert s.contract.functions.sessions(s.session_id).call()[3] == 4
    assert s.contract.functions.sessions(s.session_id).call()[3] <= 10


def test_signed_terminal_failure_is_the_only_release_signal(tmp_path, compiled):
    s = Scenario(tmp_path / 'terminal-failure', compiled)
    quote, intent, acceptance, params = s.reserve(1)
    s.provider.execute_signed(intent, quote, acceptance, request_params=params,
                              completed_at=120, terminal_failure=True)
    assert s.db.get_mandate_summary(s.mandate_id)['outstanding_amount'] == 2
    assert recover_delivery(s.db, s.provider, intent.intent_id, now=130).status == 'Cancelled'
    accounting = s.accounting()
    assert accounting['cancelled'] == 2 and accounting['outstanding'] == 0
    assert accounting['owner_debit'] == accounting['provider_credit'] == 0
    record_case('terminal-failure', s, 'Signed FAILED releases exactly one reservation')


def test_sqlite_admission_cap_is_atomic_under_concurrent_requests(tmp_path, compiled):
    s = Scenario(tmp_path / 'concurrency', compiled)
    prepared = [s.prepare_purchase(index) for index in range(1, 6)]

    def admit(row):
        quote, intent, _ = row
        try:
            s.db.admit_and_reserve(intent, quote=quote, now=100)
            return 'Reserved'
        except OutstandingCapExceeded:
            return 'CapExceeded'

    with ThreadPoolExecutor(max_workers=5) as workers:
        outcomes = list(workers.map(admit, prepared))
    assert outcomes.count('Reserved') == 2
    assert outcomes.count('CapExceeded') == 3
    assert s.db.get_mandate_summary(s.mandate_id)['outstanding_amount'] == 4
    record_case('admission-concurrency', s, 'Five concurrent 2-unit requests admit two',
                outcomes=outcomes)


def test_contract_session_budget_rejects_over_cap(tmp_path, compiled):
    s = Scenario(tmp_path / 'budget', compiled)
    transact_signed(s.web3, s.contract.functions.settleBatch(
        s.session_id, Web3.keccak(text='first'), [s.payee.address], [8]), s.gateway)
    tx = s.contract.functions.settleBatch(
        s.session_id, Web3.keccak(text='over-cap'),
        [s.payee.address], [3]).build_transaction({
            'from': s.gateway.address,
            'nonce': s.web3.eth.get_transaction_count(s.gateway.address),
            'gas': 1_000_000, 'gasPrice': s.web3.eth.gas_price,
            'chainId': s.web3.eth.chain_id})
    signed = s.gateway.sign_transaction(tx)
    receipt = s.web3.eth.wait_for_transaction_receipt(
        s.web3.eth.send_raw_transaction(signed.raw_transaction))
    assert receipt.status == 0
    assert s.contract.functions.sessions(s.session_id).call()[3] == 8
    assert not s.contract.functions.processedBatches(
        s.session_id, Web3.keccak(text='over-cap')).call()


def test_parallel_windows_cannot_persist_same_gateway_nonce(tmp_path, compiled):
    s = Scenario(tmp_path / 'nonce', compiled)
    first, second = s.deliver(1), s.deliver(2)
    one = s.window('nonce-one', first)
    two = s.window('nonce-two', second)
    signed_one, signed_two = s.chain.prepare(one), s.chain.prepare(two)
    assert signed_one['nonce'] == signed_two['nonce']
    s.db.record_window_attempt('nonce-one', signed_one, now=140)
    with pytest.raises(sqlite3.IntegrityError):
        s.db.record_window_attempt('nonce-two', signed_two, now=140)
    assert recover_window(s.db, s.chain, 'nonce-one', now=150).status == 'Settled'
    assert recover_window(s.db, s.chain, 'nonce-two', now=151).status == 'Settled'
    assert s.accounting()['four_party_difference'] == 0


def test_confirmed_revert_requires_explicit_same_window_retry(tmp_path, compiled):
    s = Scenario(tmp_path / 'reverted', compiled, credit=2)
    intent_id = s.deliver(1)
    window = s.window('revert-window', intent_id)
    prepared = s.db.record_window_attempt('revert-window', s.chain.prepare(window), now=140)

    other_gateway = Account.create()
    fund_account(s.web3, s.admin, other_gateway.address)
    other_session = Web3.keccak(text='competing-session')
    transact_signed(s.web3, s.contract.functions.createSession(
        other_session, other_gateway.address, 2), s.owner)
    transact_signed(s.web3, s.contract.functions.settleBatch(
        other_session, Web3.keccak(text='competing-spend'),
        [s.payee.address], [1]), other_gateway)
    s.chain.broadcast(prepared)
    assert recover_window(s.db, s.chain, 'revert-window', now=150).status == 'Failed'
    assert s.db.get_window_attempts('revert-window')[0]['status'] == 'Failed'
    assert s.db.get_payment(intent_id)['state'] == 'Batched'
    transact(s.web3, s.contract.functions.credit(s.owner.address, 1), s.admin)
    s.credited += 1
    assert recover_window(s.db, s.chain, 'revert-window', now=151).status == 'Failed'
    assert recover_window(s.db, s.chain, 'revert-window', now=152,
                          retry_failed=True).status == 'Settled'
    attempts = s.db.get_window_attempts('revert-window')
    assert [attempt['status'] for attempt in attempts] == ['Failed', 'Confirmed']
    assert attempts[0]['tx_hash'] != attempts[1]['tx_hash']
    assert s.contract.functions.processedBatches(
        s.session_id, Web3.keccak(text='revert-window')).call()
    assert s.contract.functions.sessions(s.session_id).call()[3] == 2
