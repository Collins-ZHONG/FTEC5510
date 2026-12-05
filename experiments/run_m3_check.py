"""M3 global scheduling of signed purchases into one M2 settlement window."""

from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
import tempfile

from eth_account import Account
from web3 import Web3

from contracts.evm_client import compile_contract, deploy_ledger, fund_account, transact, transact_signed
from contracts.recovery_client import WindowChainClient
from core.crypto import digest_json, sign_record
from core.ledger_db import LedgerDB
from core.models import AuthorizationMandate, GatewayAcceptance, PaymentIntent
from core.scheduled_settlement import run_scheduler_tick
from core.scheduler import GasCalibration, LSMAdaptivePolicy, LSMConfig
from experiments.run_check import to_bytes32_id
from services.mock_services import MockServiceRegistry, SignedMockServiceRegistry


WORKLOAD = ('data',) * 7 + ('compute',) * 3
DEFAULT_CALIBRATION = Path('outputs/v3_m2/gas/gas_comparison.json')


def run_m3_check(*, db_path: Path | None = None, provider_db_path: Path | None = None,
                 output_path: Path | None = Path('outputs/v3_m3/scheduler_check.json'),
                 calibration: GasCalibration | None = None,
                 compiled: dict | None = None) -> dict:
    if calibration is None:
        calibration = GasCalibration.from_m2_file(DEFAULT_CALIBRATION)
        source = Path(__file__).resolve().parents[1] / 'contracts' / 'SettlementLedger.sol'
        if hashlib.sha256(source.read_bytes()).hexdigest() != calibration.contract_source_sha256:
            raise ValueError('M2 Gas calibration was measured with a different contract source')
    owner, agent, gateway, data, compute = (
        Account.from_key(Web3.keccak(text=f'ftec5510-m3-{role}'))
        for role in ('owner', 'agent', 'gateway', 'data', 'compute')
    )
    registry = MockServiceRegistry.default(data_payee=data.address, compute_payee=compute.address)
    mandate_id, cap, admission_cap = 'mandate-v3-m3', 80, 60
    web3, contract, _ = deploy_ledger(compiled or compile_contract())
    admin = web3.eth.accounts[0]
    fund_account(web3, admin, owner.address)
    fund_account(web3, admin, gateway.address)
    transact(web3, contract.functions.credit(owner.address, cap), admin)
    session_id = to_bytes32_id(mandate_id)
    transact_signed(web3, contract.functions.createSession(session_id, gateway.address, cap), owner)

    context = tempfile.TemporaryDirectory() if db_path is None or provider_db_path is None else nullcontext(None)
    with context as root:
        db = LedgerDB(db_path or Path(root) / 'gateway.db')
        db.initialize()
        provider = SignedMockServiceRegistry(
            registry.specs, provider_ids={'data': 'provider-data', 'compute': 'provider-compute'},
            provider_keys={'data': data.key, 'compute': compute.key},
            trusted_gateway=gateway.address, db_path=provider_db_path or Path(root) / 'provider.db',
        )
        mandate = AuthorizationMandate(
            mandate_id=mandate_id, owner=owner.address, agent=agent.address,
            session_cap=cap, max_per_tx=15, allowed_endpoints=('data', 'compute'),
            expires_at=1000,
        )
        mandate = mandate.model_copy(update={'signature': sign_record(mandate, owner.key)})
        db.register_mandate(
            mandate, trusted_owner=owner.address, endpoint_payees=registry.endpoint_payees(),
            endpoint_providers=provider.endpoint_providers(), trusted_gateway=gateway.address,
            admission_cap=admission_cap,
        )
        policy = LSMAdaptivePolicy(calibration, LSMConfig())
        chain = WindowChainClient(web3, contract, gateway)
        chain_receipts = []

        ticks = []
        for index, endpoint in enumerate(WORKLOAD, start=1):
            params = {'sequence': index}
            quote = provider.quote(endpoint, params, quote_id=f'quote-m3-{index}', expires_at=500)
            intent = PaymentIntent(
                intent_id=f'intent-m3-{index:02d}', mandate_id=mandate_id,
                endpoint=endpoint, payee=quote.payee, amount=quote.amount,
                nonce=f'nonce-m3-{index}', idempotency_key=f'idem-m3-{index}',
                quote_id=quote.quote_id, param_hash=quote.param_hash,
            )
            intent = intent.model_copy(update={'signature': sign_record(intent, agent.key)})
            db.admit_and_reserve(intent, quote=quote, now=100 + index)
            acceptance = GatewayAcceptance(
                acceptance_id=f'accept-m3-{index}', intent_id=intent.intent_id,
                mandate_id=mandate_id, provider_id=quote.provider_id,
                reserved_amount=intent.amount,
                intent_digest=digest_json(intent.model_dump(mode='json')),
                quote_digest=digest_json(quote.model_dump(mode='json')),
                issued_at=120 + index,
            )
            acceptance = acceptance.model_copy(update={
                'signature': sign_record(acceptance, gateway.key)})
            db.record_acceptance(acceptance)
            service_receipt, result = provider.execute_signed(
                intent, quote, acceptance, request_params=params, completed_at=140 + index)
            now = 200.0 + index * 0.2
            db.record_verified_receipt(service_receipt, result, now=now)
            tick = run_scheduler_tick(
                db, policy, mandate_id, now=now, gas_multiplier=3.0,
                chain_client=chain,
            )
            if tick.window_id is not None and tick.status == 'Settled':
                window = db.get_settlement_window(tick.window_id)
                raw = web3.eth.get_transaction_receipt(window['tx_hash'])
                parsed = chain.inspect(window, db.get_window_attempts(tick.window_id)[-1]).receipt
                chain_receipts.append({'parsed': parsed, 'raw': json.loads(Web3.to_json(raw))})
            ticks.append({'intent_id': intent.intent_id, 'decision_id': tick.decision_id,
                          'reason': tick.decision.reason, 'submit': tick.decision.submit,
                          'target_count': tick.decision.target_count,
                          'actual_count': tick.decision.actual_count,
                          'window_id': tick.window_id, 'status': tick.status,
                          'next_wakeup_at': tick.next_wakeup_at})

        decisions = db.get_scheduler_decisions(mandate_id)
        windows = [db.get_settlement_window(tick['window_id']) for tick in ticks
                   if tick['window_id'] is not None]
        account = db.get_mandate_summary(mandate_id)
        credits = {'data': contract.functions.balances(data.address).call(),
                   'compute': contract.functions.balances(compute.address).call()}
        owner_debit = cap - contract.functions.balances(owner.address).call()
        onchain_spent = contract.functions.sessions(session_id).call()[3]
        diff = max(abs(account['settled_amount'] - 59), abs(owner_debit - 59),
                   abs(onchain_spent - 59), abs(credits['data'] - 14),
                   abs(credits['compute'] - 45), abs(account['remaining_budget'] - 21),
                   abs(sum(event['amount'] for receipt in chain_receipts
                           for event in receipt['parsed']['payments']) - 59))
        assert diff == 0 and len(windows) == 1 and len(decisions) == 10
        assert decisions[-1]['reason'] == 'LIQUIDITY_PRESSURE'
        assert account['state_counts'] == {'Settled': 10}
        signed_evidence = []
        for index in range(1, 11):
            intent_id = f'intent-m3-{index:02d}'
            evidence = db.get_payment_evidence(intent_id)
            signed_evidence.append({
                'intent_id': intent_id,
                'intent': json.loads(evidence['intent_json']),
                'quote': json.loads(evidence['quote_json']),
                'acceptance': json.loads(evidence['acceptance_json']),
                'receipt': json.loads(evidence['receipt_json']),
                'result': json.loads(evidence['result_json']),
                'result_digest': evidence['result_digest'],
            })
        summary = {
            'scenario': 'v3_m3_global_liquidity_overrides_high_gas',
            'config': decisions[-1]['snapshot']['config'],
            'calibration_contract_source_sha256': calibration.contract_source_sha256,
            'calibration_file_sha256': calibration.calibration_file_sha256,
            'gas_multiplier': 3.0, 'ticks': ticks, 'decisions': decisions,
            'windows': windows, 'chain_receipts': chain_receipts,
            'mandate': mandate.model_dump(mode='json'),
            'trusted_signers': {'owner': owner.address, 'agent': agent.address,
                                'gateway': gateway.address,
                                'providers': provider.endpoint_providers()},
            'signed_evidence': signed_evidence,
            'accounting': {'session_cap': cap, 'admission_cap': admission_cap,
                           'settled_db': account['settled_amount'],
                           'remaining_budget': account['remaining_budget'],
                           'owner_debit': owner_debit, 'provider_credits': credits,
                           'onchain_spent': onchain_spent},
            'reconciliation_diff': diff,
        }
    if output_path is not None:
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(summary, indent=2), encoding='utf-8')
    return summary


if __name__ == '__main__':
    result = run_m3_check()
    print(f"M3: {len(result['decisions'])} decisions, {len(result['windows'])} "
          f"settled window, diff={result['reconciliation_diff']}")
