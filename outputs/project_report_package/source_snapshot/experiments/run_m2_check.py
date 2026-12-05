"""Ten signed purchases, one payee-aggregated EVM settlement window."""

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
from experiments.run_check import to_bytes32_id
from services.mock_services import MockServiceRegistry, SignedMockServiceRegistry


WORKLOAD = ("data",) * 7 + ("compute",) * 3


def run_m2_check(*, db_path: Path | None = None, provider_db_path: Path | None = None,
                 output_path: Path | None = Path("outputs/v3_m2/ten_purchase.json"),
                 compiled: dict | None = None) -> dict:
    owner, agent, gateway, data, compute = (
        Account.from_key(Web3.keccak(text=f"ftec5510-m2-{role}"))
        for role in ("owner", "agent", "gateway", "data", "compute")
    )
    registry = MockServiceRegistry.default(data_payee=data.address, compute_payee=compute.address)
    mandate_id, window_id, cap = "mandate-v3-m2", "window-v3-m2-10", 80
    web3, contract, deployment = deploy_ledger(compiled or compile_contract())
    admin = web3.eth.accounts[0]
    fund_account(web3, admin, owner.address)
    fund_account(web3, admin, gateway.address)
    credit = transact(web3, contract.functions.credit(owner.address, cap), admin)
    session_id = to_bytes32_id(mandate_id)
    session = transact_signed(
        web3, contract.functions.createSession(session_id, gateway.address, cap), owner)

    context = tempfile.TemporaryDirectory() if db_path is None or provider_db_path is None else nullcontext(None)
    with context as root:
        db = LedgerDB(db_path or Path(root) / "gateway.db")
        db.initialize()
        provider = SignedMockServiceRegistry(
            registry.specs, provider_ids={"data": "provider-data", "compute": "provider-compute"},
            provider_keys={"data": data.key, "compute": compute.key},
            trusted_gateway=gateway.address, db_path=provider_db_path or Path(root) / "provider.db",
        )
        mandate = AuthorizationMandate(
            mandate_id=mandate_id, owner=owner.address, agent=agent.address,
            session_cap=cap, max_per_tx=15, allowed_endpoints=("data", "compute"),
            expires_at=1000,
        )
        mandate = mandate.model_copy(update={"signature": sign_record(mandate, owner.key)})
        db.register_mandate(
            mandate, trusted_owner=owner.address, endpoint_payees=registry.endpoint_payees(),
            endpoint_providers=provider.endpoint_providers(), trusted_gateway=gateway.address,
        )
        for index, endpoint in enumerate(WORKLOAD, start=1):
            params = {"sequence": index}
            quote = provider.quote(endpoint, params, quote_id=f"quote-m2-{index}", expires_at=500)
            intent = PaymentIntent(
                intent_id=f"intent-m2-{index:02d}", mandate_id=mandate_id,
                endpoint=endpoint, payee=quote.payee, amount=quote.amount,
                nonce=f"nonce-m2-{index}", idempotency_key=f"idem-m2-{index}",
                quote_id=quote.quote_id, param_hash=quote.param_hash,
            )
            intent = intent.model_copy(update={"signature": sign_record(intent, agent.key)})
            db.admit_and_reserve(intent, quote=quote, now=100 + index)
            acceptance = GatewayAcceptance(
                acceptance_id=f"accept-m2-{index}", intent_id=intent.intent_id,
                mandate_id=mandate_id, provider_id=quote.provider_id,
                reserved_amount=intent.amount,
                intent_digest=digest_json(intent.model_dump(mode="json")),
                quote_digest=digest_json(quote.model_dump(mode="json")),
                issued_at=120 + index,
            )
            acceptance = acceptance.model_copy(update={
                "signature": sign_record(acceptance, gateway.key)})
            db.record_acceptance(acceptance)
            service_receipt, result = provider.execute_signed(
                intent, quote, acceptance, request_params=params, completed_at=140 + index)
            db.record_verified_receipt(service_receipt, result, now=160 + index)

        intent_ids = [f"intent-m2-{index:02d}" for index in range(1, 11)]
        window = db.create_settlement_window(mandate_id, window_id, intent_ids[::-1], now=180)
        assert window["total_amount"] == 59 and len(window["groups"]) == 2
        payees = [Web3.to_checksum_address(group["payee"]) for group in window["groups"]]
        amounts = [group["amount"] for group in window["groups"]]
        chain = transact_signed(
            web3, contract.functions.settleBatch(
                session_id, to_bytes32_id(window_id), payees, amounts), gateway)
        batch_events = contract.events.BatchSettled().process_receipt(chain, errors=DISCARD)
        payment_events = contract.events.PaymentSettled().process_receipt(chain, errors=DISCARD)
        assert len(batch_events) == 1 and len(payment_events) == 2
        assert batch_events[0]["args"]["total"] == 59
        chain_receipt = {
            "status": chain.status, "transaction_hash": Web3.to_hex(chain.transactionHash),
            "session_id": Web3.to_hex(session_id), "batch_id": Web3.to_hex(to_bytes32_id(window_id)),
            "total": batch_events[0]["args"]["total"],
            "payments": [{"payee": event["args"]["payee"], "amount": event["args"]["amount"]}
                         for event in payment_events],
        }
        db.mark_window_submitted(window_id, chain_receipt, now=181)
        settled = db.mark_window_settled(window_id, chain_receipt["transaction_hash"], now=182)
        accounting = db.get_mandate_summary(mandate_id)
        provider_credits = {"data": contract.functions.balances(data.address).call(),
                            "compute": contract.functions.balances(compute.address).call()}
        owner_deducted = cap - contract.functions.balances(owner.address).call()
        onchain_spent = contract.functions.sessions(session_id).call()[3]
        diff = max(abs(accounting["settled_amount"] - 59),
                   abs(owner_deducted - 59), abs(onchain_spent - 59),
                   abs(provider_credits["data"] - 14),
                   abs(provider_credits["compute"] - 45),
                   abs(sum(event["amount"] for event in chain_receipt["payments"]) - 59),
                   abs(accounting["remaining_budget"] - 21))
        assert diff == 0 and accounting["state_counts"] == {"Settled": 10}
        signed_evidence = []
        for intent_id in intent_ids:
            evidence = db.get_payment_evidence(intent_id)
            signed_evidence.append({
                "intent_id": intent_id,
                "intent": json.loads(evidence["intent_json"]),
                "quote": json.loads(evidence["quote_json"]),
                "acceptance": json.loads(evidence["acceptance_json"]),
                "receipt": json.loads(evidence["receipt_json"]),
                "result": json.loads(evidence["result_json"]),
                "result_digest": evidence["result_digest"],
            })
        summary = {
            "scenario": "v3_m2_ten_purchase_payee_aggregation",
            "workload": {"data_count": 7, "data_price": 2,
                         "compute_count": 3, "compute_price": 15},
            "window": settled, "chain_receipt": chain_receipt,
            "mandate": mandate.model_dump(mode="json"),
            "trusted_signers": {"owner": owner.address, "agent": agent.address,
                                "gateway": gateway.address,
                                "providers": provider.endpoint_providers()},
            "signed_evidence": signed_evidence,
            "raw_chain_receipts": {
                "deployment": json.loads(Web3.to_json(deployment)),
                "credit": json.loads(Web3.to_json(credit)),
                "session": json.loads(Web3.to_json(session)),
                "settlement": json.loads(Web3.to_json(chain)),
            },
            "accounting": {"initial_cap": cap, "settled_db": accounting["settled_amount"],
                           "remaining_budget": accounting["remaining_budget"],
                           "owner_deducted": owner_deducted,
                           "provider_credits": provider_credits,
                           "onchain_spent": onchain_spent,
                           "state_counts": accounting["state_counts"]},
            "reconciliation_diff": diff,
        }
    if output_path is not None:
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    result = run_m2_check()
    print(f"M2: {len(result['window']['items'])} purchases -> "
          f"{len(result['window']['groups'])} payees; total=59, "
          f"reconciliation diff={result['reconciliation_diff']}")
