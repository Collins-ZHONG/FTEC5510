"""M1 signed-evidence purchase and local EVM reconciliation."""

from contextlib import nullcontext
import json
from pathlib import Path
import tempfile

from eth_account import Account
from web3 import Web3
from web3.logs import DISCARD

from contracts.evm_client import compile_contract, deploy_ledger, fund_account, transact, transact_signed
from core.crypto import digest_json, sign_record
from core.ledger_db import LedgerDB
from core.models import AuthorizationMandate, GatewayAcceptance, PaymentIntent
from experiments.run_check import PURCHASE_SEQUENCE, to_bytes32_id
from services.mock_services import MockServiceRegistry, SignedMockServiceRegistry


def run_v3_check(*, db_path: Path | None = None, provider_db_path: Path | None = None,
                 output_path: Path | None = Path('outputs/v3_m1_summary.json'),
                 compiled: dict | None = None) -> dict:
    owner, agent, gateway, data, compute = (
        Account.from_key(Web3.keccak(text=f'ftec5510-m1-{role}'))
        for role in ('owner', 'agent', 'gateway', 'data', 'compute')
    )
    registry = MockServiceRegistry.default(data_payee=data.address, compute_payee=compute.address)
    keys = {'data': data.key, 'compute': compute.key}
    mandate_id = 'mandate-v3-m1'
    cap = 50
    web3, contract, _ = deploy_ledger(compiled or compile_contract())
    admin = web3.eth.accounts[0]
    fund_account(web3, admin, owner.address)
    fund_account(web3, admin, gateway.address)
    transact(web3, contract.functions.credit(owner.address, cap), admin)
    session = to_bytes32_id(mandate_id)
    transact_signed(web3, contract.functions.createSession(session, gateway.address, cap), owner)

    context = tempfile.TemporaryDirectory() if db_path is None or provider_db_path is None else nullcontext(None)
    with context as root:
        db = LedgerDB(db_path or Path(root) / 'gateway.db')
        db.initialize()
        provider = SignedMockServiceRegistry(
            registry.specs, provider_ids={'data': 'provider-data', 'compute': 'provider-compute'},
            provider_keys=keys, trusted_gateway=gateway.address,
            db_path=provider_db_path or Path(root) / 'provider.db',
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
        )

        purchases = []
        for index, (endpoint, amount) in enumerate(PURCHASE_SEQUENCE, start=1):
            params = {'seq': index}
            quote = provider.quote(endpoint, params, quote_id=f'quote-m1-{index}', expires_at=500)
            intent = PaymentIntent(
                intent_id=f'intent-m1-{index}', mandate_id=mandate_id, endpoint=endpoint,
                payee=quote.payee, amount=amount, nonce=f'nonce-m1-{index}',
                idempotency_key=f'idem-m1-{index}', quote_id=quote.quote_id,
                param_hash=quote.param_hash,
            )
            intent = intent.model_copy(update={'signature': sign_record(intent, agent.key)})
            payment, created = db.admit_and_reserve(intent, quote=quote, now=100 + index)
            assert created and payment['state'] == 'Reserved'
            acceptance = GatewayAcceptance(
                acceptance_id=f'acceptance-m1-{index}', intent_id=intent.intent_id,
                mandate_id=mandate_id, provider_id=quote.provider_id,
                reserved_amount=amount,
                intent_digest=digest_json(intent.model_dump(mode='json')),
                quote_digest=digest_json(quote.model_dump(mode='json')),
                issued_at=110 + index,
            )
            acceptance = acceptance.model_copy(update={
                'signature': sign_record(acceptance, gateway.key)})
            db.record_acceptance(acceptance)
            receipt, result = provider.execute_signed(
                intent, quote, acceptance, request_params=params, completed_at=120 + index)
            payable = db.record_verified_receipt(receipt, result, now=130 + index)
            assert payable['state'] == 'Payable'
            assert provider.get_status(intent.intent_id) == (receipt, result)
            purchases.append({'intent_id': intent.intent_id, 'endpoint': endpoint,
                              'payee': intent.payee, 'amount': amount,
                              'receipt_hash': receipt.result_hash})

        batches = []
        event_amount = 0
        event_count = 0
        for index, endpoint in enumerate(('data', 'compute'), start=1):
            items = [item for item in purchases if item['endpoint'] == endpoint]
            batch_id = f'batch-m1-{endpoint}'
            digest = digest_json({'mandate_id': mandate_id, 'items': items})
            batch = db.create_batch(
                mandate_id, batch_id, [item['intent_id'] for item in items], digest,
                provider_id=provider.provider_ids[endpoint], now=150 + index)
            receipt = transact_signed(
                web3, contract.functions.settleBatch(
                    session, to_bytes32_id(batch_id),
                    [item['payee'] for item in items], [item['amount'] for item in items]),
                gateway,
            )
            assert receipt.status == 1
            batch_events = contract.events.BatchSettled().process_receipt(receipt, errors=DISCARD)
            payment_events = contract.events.PaymentSettled().process_receipt(receipt, errors=DISCARD)
            assert len(batch_events) == 1 and len(payment_events) == len(items)
            assert batch_events[0]['args']['total'] == batch['total_amount']
            event_amount += sum(event['args']['amount'] for event in payment_events)
            event_count += len(payment_events)
            tx_hash = Web3.to_hex(receipt.transactionHash)
            db.mark_batch_submitted(batch_id, tx_hash, now=160 + index)
            db.mark_batch_settled(batch_id, tx_hash, now=170 + index)
            batches.append({'batch_id': batch_id, 'provider_id': batch['provider_id'],
                            'amount': batch['total_amount'], 'tx_hash': tx_hash,
                            'gas_used': receipt.gasUsed})

        accounting = db.get_mandate_summary(mandate_id)
        settled = accounting['settled_amount']
        owner_deducted = cap - contract.functions.balances(owner.address).call()
        provider_credits = {endpoint: contract.functions.balances(account.address).call()
                            for endpoint, account in (('data', data), ('compute', compute))}
        onchain_spent = contract.functions.sessions(session).call()[3]
        expected_by_endpoint = {endpoint: sum(item['amount'] for item in purchases
                                              if item['endpoint'] == endpoint)
                                for endpoint in ('data', 'compute')}
        diff = max(abs(settled - owner_deducted),
                   abs(settled - sum(provider_credits.values())),
                   abs(settled - onchain_spent),
                   abs(settled - event_amount),
                   abs(len(purchases) - event_count),
                   abs(cap - accounting['remaining_budget'] - settled),
                   *(abs(expected_by_endpoint[endpoint] - provider_credits[endpoint])
                     for endpoint in expected_by_endpoint))
        assert diff == 0
        assert accounting['state_counts'] == {'Settled': len(PURCHASE_SEQUENCE)}
        signed_evidence = []
        for item in purchases:
            stored = db.get_payment_evidence(item['intent_id'])
            signed_evidence.append({
                'intent_id': item['intent_id'],
                'intent': json.loads(stored['intent_json']),
                'quote': json.loads(stored['quote_json']),
                'acceptance': json.loads(stored['acceptance_json']),
                'receipt': json.loads(stored['receipt_json']),
                'result': json.loads(stored['result_json']),
                'result_digest': stored['result_digest'],
            })
        summary = {
            'scenario': 'v3_m1_signed_evidence', 'reconciliation_diff': diff,
            'mandate': mandate.model_dump(mode='json'),
            'initial_cap': cap, 'settled_db': settled,
            'remaining_budget': accounting['remaining_budget'],
            'onchain_owner_deducted': owner_deducted,
            'onchain_provider_credits': provider_credits,
            'onchain_event_amount': event_amount, 'onchain_event_count': event_count,
            'trusted_signers': {'owner': owner.address, 'agent': agent.address,
                                'gateway': gateway.address,
                                'providers': provider.endpoint_providers()},
            'state_counts': accounting['state_counts'],
            'evidence_count': len(purchases), 'purchases': purchases, 'batches': batches,
            'signed_evidence': signed_evidence,
        }
    if output_path is not None:
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(summary, indent=2), encoding='utf-8')
    return summary


if __name__ == '__main__':
    result = run_v3_check()
    print(f"v3 M1: {result['evidence_count']} verified purchases, "
          f"{result['settled_db']} settled, reconciliation diff={result['reconciliation_diff']}")
    print('Output JSON: outputs/v3_m1_summary.json')
