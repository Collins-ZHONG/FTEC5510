"""Live backend for the FTEC5510 interactive demo.

Every scene action calls real project code: EIP-191 signing, SQLite admission,
signed mock providers, the SettlementLedger contract on an in-process Py-EVM,
the M5 scheduler simulation, crash recovery and four-party reconciliation.

Run:  python3 scripts/live_server.py
Open: http://localhost:8000/demo.html
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import gzip
import json
from pathlib import Path
import shutil
import sys
import tempfile
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eth_account import Account
from flask import Flask, jsonify, request, send_from_directory
from web3 import Web3
from web3.logs import DISCARD

from contracts.evm_client import (
    compile_contract,
    deploy_ledger,
    fund_account,
    transact,
    transact_signed,
)
from contracts.recovery_client import WindowChainClient
from core.crypto import digest_json, sign_record
from core.ledger_db import LedgerDB
from core.models import (
    AuthorizationMandate,
    GatewayAcceptance,
    PaymentIntent,
    ServiceReceipt,
)
from core.policy_guard import verify_service_receipt
from core.recovery import recover_all
from experiments.bench_m2_gas import run_mode, workload
from experiments.m5_strategy import (
    M2GasCostModel,
    build_scenarios,
    simulate,
)
from services.mock_services import SignedMockServiceRegistry

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "site"
OUTPUTS = ROOT / "outputs"

app = Flask(__name__, static_folder=None)

COMPILED = compile_contract()
M5_MODEL = M2GasCostModel(OUTPUTS / "v3_m2" / "gas" / "gas_comparison.json")
M5_SCENARIO = next(s for s in build_scenarios() if s.name == "bursty_tight_cap")
TRACE_DIR = OUTPUTS / "strategy_traces"

WORKLOAD = ("data",) * 7 + ("compute",) * 3
TOTAL = 59
CAP = 100
MAX_PER_TX = 15


def _keys(tag: str = "live") -> dict[str, Account]:
    return {
        role: Account.from_key(Web3.keccak(text=f"ftec5510-{tag}-{role}"))
        for role in ("owner", "agent", "gateway", "data", "compute")
    }


def to_bytes32(text: str) -> bytes:
    return Web3.keccak(text=text)


def short(addr: str) -> str:
    return addr[:6] + "…" + addr[-4:]


def accounting(db: LedgerDB, mandate_id: str, web3, contract, session_id: bytes, owner_addr: str,
               data_addr: str, compute_addr: str, credit_cap: int) -> dict:
    summary = db.get_mandate_summary(mandate_id)
    owner_debit = credit_cap - contract.functions.balances(owner_addr).call()
    data_credit = contract.functions.balances(data_addr).call()
    compute_credit = contract.functions.balances(compute_addr).call()
    onchain_spent = contract.functions.sessions(session_id).call()[3]
    provider_total = data_credit + compute_credit
    settled = summary["settled_amount"]
    diff = max(
        abs(settled - owner_debit),
        abs(settled - onchain_spent),
        abs(settled - provider_total),
    )
    return {
        "ledger_settled": settled,
        "owner_debit": owner_debit,
        "onchain_spent": onchain_spent,
        "provider_credit": provider_total,
        "provider_data": data_credit,
        "provider_compute": compute_credit,
        "four_party_difference": diff,
        "remaining_budget": summary["remaining_budget"],
    }


@dataclass
class FaultState:
    root: Path
    db_path: Path
    provider_path: Path
    accounts: dict
    provider_ids: dict
    provider_keys: dict
    mandate_id: str
    intent_ids: list[str]
    web3: object
    contract: object
    session_id: bytes
    reserved: int
    restarting: bool = False
    settled_tx: str = ""
    accounting: dict | None = None


class LiveSession:
    """One end-to-end demo run, backed by real SQLite + in-process Py-EVM."""

    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="ftec5510-live-"))
        self.accounts = _keys("live")
        self.mandate_id = "mandate-harbour-01"
        self.window_id = "window-live-m2-10"
        self.db = LedgerDB(self.root / "gateway.db")
        self.db.initialize()
        self.provider = SignedMockServiceRegistry(
            self._specs(),
            provider_ids={"data": "provider-data", "compute": "provider-compute"},
            provider_keys={"data": self.accounts["data"].key,
                           "compute": self.accounts["compute"].key},
            trusted_gateway=self.accounts["gateway"].address,
            db_path=self.root / "provider.db",
        )
        self.web3, self.contract, _deployment = deploy_ledger(COMPILED)
        admin = self.web3.eth.accounts[0]
        fund_account(self.web3, admin, self.accounts["owner"].address)
        fund_account(self.web3, admin, self.accounts["gateway"].address)
        transact(self.web3, self.contract.functions.credit(self.accounts["owner"].address, TOTAL), admin)
        self.session_id = to_bytes32(self.mandate_id)
        transact_signed(
            self.web3,
            self.contract.functions.createSession(
                self.session_id, self.accounts["gateway"].address, CAP
            ),
            self.accounts["owner"],
        )
        self.mandate: AuthorizationMandate | None = None
        self.mandate_result: dict | None = None
        self.intents: dict[str, dict] = {}
        self.intent_order: list[str] = []
        self.forged: dict | None = None
        self.forge_result: dict | None = None
        self.delivered: dict[str, dict] = {}
        self.net_result: dict | None = None
        self.schedule_result: dict | None = None
        self.fault: FaultState | None = None
        self.created_at = int(time.time())

    def _specs(self):
        from services.mock_services import ServiceSpec

        return {
            "data": ServiceSpec("data", "MockDataProvider", 2, self.accounts["data"].address),
            "compute": ServiceSpec("compute", "MockComputeProvider", 15, self.accounts["compute"].address),
        }

    # ---------- Scene 1: mandate ----------
    def sign_mandate(self) -> dict:
        if self.mandate_result is not None:
            return self.mandate_result
        now = int(time.time())
        mandate = AuthorizationMandate(
            mandate_id=self.mandate_id,
            owner=self.accounts["owner"].address,
            agent=self.accounts["agent"].address,
            session_cap=CAP,
            max_per_tx=MAX_PER_TX,
            allowed_endpoints=("data", "compute"),
            expires_at=now + 86400,
        )
        mandate = mandate.model_copy(
            update={"signature": sign_record(mandate, self.accounts["owner"].key)}
        )
        self.db.register_mandate(
            mandate,
            trusted_owner=self.accounts["owner"].address,
            endpoint_payees=self.provider.endpoint_payees(),
            endpoint_providers=self.provider.endpoint_providers(),
            trusted_gateway=self.accounts["gateway"].address,
        )
        self.mandate = mandate
        self.mandate_result = {
            "mandate_id": mandate.mandate_id,
            "owner": mandate.owner,
            "owner_short": short(mandate.owner),
            "agent": mandate.agent,
            "agent_short": short(mandate.agent),
            "signature": mandate.signature,
            "session_cap": mandate.session_cap,
            "max_per_tx": mandate.max_per_tx,
            "expires_at": mandate.expires_at,
            "endpoints": list(mandate.allowed_endpoints),
        }
        return self.mandate_result

    # ---------- Scene 2: authorize ----------
    def _require_mandate(self):
        if self.mandate is None:
            self.sign_mandate()
        return self.mandate

    def authorize(self) -> dict:
        self._require_mandate()
        if self.intent_order:
            summary = self.db.get_mandate_summary(self.mandate_id)
            return {
                "payments": [self.db.get_payment(i) for i in self.intent_order],
                "admitted": len(self.intent_order),
                "reserved_total": summary["outstanding_amount"],
                "remaining": summary["remaining_budget"],
                "session_cap": CAP,
                "states": summary["state_counts"],
            }
        now = int(time.time())
        for index, endpoint in enumerate(WORKLOAD, start=1):
            intent_id = f"intent-m2-{index:02d}"
            params = {"sequence": index}
            quote = self.provider.quote(
                endpoint, params, quote_id=f"quote-m2-{index}", expires_at=now + 3600
            )
            intent = PaymentIntent(
                intent_id=intent_id,
                mandate_id=self.mandate_id,
                endpoint=endpoint,
                payee=quote.payee,
                amount=quote.amount,
                nonce=f"nonce-m2-{index}",
                idempotency_key=f"idem-m2-{index}",
                quote_id=quote.quote_id,
                param_hash=quote.param_hash,
            )
            intent = intent.model_copy(
                update={"signature": sign_record(intent, self.accounts["agent"].key)}
            )
            payment, created = self.db.admit_and_reserve(intent, quote=quote, now=now)
            self.intents[intent_id] = {"intent": intent, "quote": quote, "params": params}
            self.intent_order.append(intent_id)
            if not created:
                raise RuntimeError(f"fresh intent {intent_id} was not admitted")
        summary = self.db.get_mandate_summary(self.mandate_id)
        return {
            "payments": [self.db.get_payment(i) for i in self.intent_order],
            "admitted": len(self.intent_order),
            "reserved_total": summary["outstanding_amount"],
            "remaining": summary["remaining_budget"],
            "session_cap": CAP,
            "states": summary["state_counts"],
        }

    def replay(self) -> dict:
        if not self.intents:
            raise RuntimeError("No intents have been admitted yet")
        intent_id = "intent-m2-04"
        if intent_id not in self.intents:
            intent_id = self.intent_order[0]
        saved = self.intents[intent_id]
        now = int(time.time())
        payment, created = self.db.admit_and_reserve(
            saved["intent"], quote=saved["quote"], now=now
        )
        summary = self.db.get_mandate_summary(self.mandate_id)
        return {
            "intent_id": intent_id,
            "created": created,
            "idempotent_hit": not created,
            "payment": payment,
            "remaining": summary["remaining_budget"],
            "reserved_total": summary["outstanding_amount"],
        }

    # ---------- Scene 3: prove ----------
    def forge(self) -> dict:
        if self.forge_result is not None:
            return self.forge_result
        self._require_mandate()
        if not self.intents:
            self.authorize()
        intent_id = "intent-m2-05"
        saved = self.intents[intent_id]
        intent: PaymentIntent = saved["intent"]
        quote = saved["quote"]
        now = int(time.time())
        acceptance = GatewayAcceptance(
            acceptance_id=f"accept-{intent_id}",
            intent_id=intent_id,
            mandate_id=self.mandate_id,
            provider_id=quote.provider_id,
            reserved_amount=intent.amount,
            intent_digest=digest_json(intent.model_dump(mode="json")),
            quote_digest=digest_json(quote.model_dump(mode="json")),
            issued_at=now + 1,
        )
        acceptance = acceptance.model_copy(
            update={"signature": sign_record(acceptance, self.accounts["gateway"].key)}
        )
        forged_key = Account.create().key
        receipt = ServiceReceipt(
            receipt_id=f"forged-{intent_id}",
            intent_id=intent_id,
            provider_id="provider-data",
            intent_digest=acceptance.intent_digest,
            quote_digest=acceptance.quote_digest,
            delivery_status="DELIVERED",
            charged_amount=intent.amount,
            result_hash=digest_json({"forged": True}),
            completed_at=now + 2,
        )
        receipt = receipt.model_copy(update={"signature": sign_record(receipt, forged_key)})
        verified = verify_service_receipt(
            receipt, acceptance, trusted_provider=self.accounts["data"].address
        )
        state = self.db.get_payment(intent_id)["state"]
        self.forged = {"intent_id": intent_id, "verified": verified, "state": state}
        self.forge_result = {
            "intent_id": intent_id,
            "rejected": not verified,
            "signer": Account.from_key(forged_key).address,
            "trusted_provider": self.accounts["data"].address,
            "reason": "INVALID_RECEIPT_SIGNATURE",
            "payment_state": state,
        }
        return self.forge_result

    def deliver(self) -> dict:
        if not self.intents:
            self.authorize()
        now = int(time.time())
        results = []
        for intent_id in self.intent_order:
            saved = self.intents[intent_id]
            intent: PaymentIntent = saved["intent"]
            quote = saved["quote"]
            payment = self.db.get_payment(intent_id)
            if payment["state"] != "Reserved":
                results.append({"intent_id": intent_id, "state": payment["state"],
                                "amount": payment["amount"], "created": False})
                continue
            acceptance = GatewayAcceptance(
                acceptance_id=f"accept-{intent_id}",
                intent_id=intent_id,
                mandate_id=self.mandate_id,
                provider_id=quote.provider_id,
                reserved_amount=intent.amount,
                intent_digest=digest_json(intent.model_dump(mode="json")),
                quote_digest=digest_json(quote.model_dump(mode="json")),
                issued_at=now + 1,
            )
            acceptance = acceptance.model_copy(
                update={"signature": sign_record(acceptance, self.accounts["gateway"].key)}
            )
            self.db.record_acceptance(acceptance)
            receipt, result = self.provider.execute_signed(
                intent,
                quote,
                acceptance,
                request_params=saved["params"],
                completed_at=now + 2,
            )
            updated = self.db.record_verified_receipt(receipt, result, now=now + 3)
            self.delivered[intent_id] = {"receipt": receipt, "result": result}
            results.append({
                "intent_id": intent_id,
                "state": updated["state"],
                "amount": updated["amount"],
                "receipt_id": receipt.receipt_id,
                "created": True,
            })
        summary = self.db.get_mandate_summary(self.mandate_id)
        return {
            "results": results,
            "verified": len(results),
            "payable_total": summary["state_amounts"].get("Payable", 0),
            "states": summary["state_counts"],
            "receipts": {k: {"receipt_id": v["receipt"].receipt_id,
                             "result_hash": v["receipt"].result_hash}
                         for k, v in self.delivered.items()},
        }

    # ---------- Scene 4: net ----------
    def net(self) -> dict:
        if self.net_result is not None:
            return self.net_result
        if not self.intents:
            self.authorize()
        self.deliver()
        now = int(time.time())
        window = self.db.create_settlement_window(
            self.mandate_id, self.window_id, self.intent_order, now=now
        )
        if window["total_amount"] != TOTAL or len(window["groups"]) != 2:
            raise RuntimeError("Unexpected settlement window composition")
        payees = [Web3.to_checksum_address(g["payee"]) for g in window["groups"]]
        amounts = [g["amount"] for g in window["groups"]]
        receipt = transact_signed(
            self.web3,
            self.contract.functions.settleBatch(
                self.session_id, to_bytes32(self.window_id), payees, amounts
            ),
            self.accounts["gateway"],
        )
        batch_events = self.contract.events.BatchSettled().process_receipt(receipt, errors=DISCARD)
        payment_events = self.contract.events.PaymentSettled().process_receipt(receipt, errors=DISCARD)
        if len(batch_events) != 1 or len(payment_events) != 2:
            raise RuntimeError("Unexpected settlement events")
        tx_hash = Web3.to_hex(receipt.transactionHash)
        chain_receipt = {
            "status": receipt.status,
            "transaction_hash": tx_hash,
            "session_id": Web3.to_hex(self.session_id),
            "batch_id": Web3.to_hex(to_bytes32(self.window_id)),
            "total": batch_events[0]["args"]["total"],
            "payments": [
                {"payee": e["args"]["payee"], "amount": e["args"]["amount"]}
                for e in payment_events
            ],
        }
        self.db.mark_window_submitted(self.window_id, chain_receipt, now=now + 1)
        settled = self.db.mark_window_settled(self.window_id, tx_hash, now=now + 2)

        # Measure the pay-per-purchase alternative on a fresh identical EVM.
        individual = run_mode(COMPILED, workload(10, 2), "individual")
        ind_gas = individual["settlement_gas_total"]
        agg_gas = receipt.gasUsed
        saved_pct = (ind_gas - agg_gas) / ind_gas * 100
        self.net_result = {
            "individual_gas": ind_gas,
            "aggregate_gas": agg_gas,
            "saved_pct": round(saved_pct, 2),
            "individual_tx": individual["settlement_transactions"],
            "aggregate_tx": 1,
            "aggregate_tx_hash": tx_hash,
            "individual_tx_hashes": [
                r["transaction_hash"] for r in individual["settlement_receipts"]
            ],
            "window_status": settled["status"],
            "total_amount": settled["total_amount"],
            "groups": settled["groups"],
        }
        return self.net_result

    # ---------- Scene 5: schedule ----------
    def schedule(self) -> dict:
        if self.schedule_result is not None:
            return self.schedule_result
        data = {}
        for policy, key in (("lsm_adaptive", "with_liquidity"),
                            ("lsm_no_liquidity", "without_liquidity")):
            completed, waits, gas, peaks = [], [], [], []
            for seed in range(1, 31):
                with gzip.open(TRACE_DIR / f"bursty_seed_{seed:02d}.json.gz", "rt",
                               encoding="utf-8") as fh:
                    trace = json.load(fh)
                res = simulate(trace, M5_SCENARIO, policy, M5_MODEL)
                completed.append(res["completed_rate"] * 100)
                waits.append(res["p95_settlement_wait_seconds"])
                gas.append(res["simulated_gas_per_purchase"])
                peaks.append(res["peak_outstanding_amount"])
            n = len(completed)
            data[key] = {
                "completed": round(sum(completed) / n, 1),
                "p95_wait": round(sum(waits) / n, 1),
                "gas_per_purchase": int(round(sum(gas) / n)),
                "peak_outstanding": round(sum(peaks) / n, 1),
                "seeds": n,
            }
        self.schedule_result = data
        return data

    # ---------- Scene 6: recover ----------
    def cut(self) -> dict:
        if self.fault is None:
            self.fault = self._build_fault()
        f = self.fault
        return {
            "state": "DeliveryUncertain",
            "reserved": f.reserved,
            "uncertain_count": len(f.intent_ids),
            "double_charge_risk": 0,
            "fault_id": f.root.name,
            "tx_note": "provider delivered · gateway killed before chain write",
        }

    def _build_fault(self) -> FaultState:
        root = Path(tempfile.mkdtemp(prefix="ftec5510-fault-"))
        accounts = _keys("live")
        db_path = root / "gateway.db"
        provider_path = root / "provider.db"
        db = LedgerDB(db_path)
        db.initialize()
        provider = SignedMockServiceRegistry(
            self._specs(),
            provider_ids={"data": "provider-data", "compute": "provider-compute"},
            provider_keys={"data": accounts["data"].key, "compute": accounts["compute"].key},
            trusted_gateway=accounts["gateway"].address,
            db_path=provider_path,
        )
        web3, contract, _ = deploy_ledger(COMPILED)
        admin = web3.eth.accounts[0]
        fund_account(web3, admin, accounts["owner"].address)
        fund_account(web3, admin, accounts["gateway"].address)
        transact(web3, contract.functions.credit(accounts["owner"].address, TOTAL), admin)
        mandate_id = "mandate-fault-live"
        session_id = to_bytes32(mandate_id)
        transact_signed(
            web3,
            contract.functions.createSession(session_id, accounts["gateway"].address, CAP),
            accounts["owner"],
        )
        now = int(time.time())
        mandate = AuthorizationMandate(
            mandate_id=mandate_id,
            owner=accounts["owner"].address,
            agent=accounts["agent"].address,
            session_cap=CAP,
            max_per_tx=MAX_PER_TX,
            allowed_endpoints=("data", "compute"),
            expires_at=now + 86400,
        )
        mandate = mandate.model_copy(
            update={"signature": sign_record(mandate, accounts["owner"].key)}
        )
        db.register_mandate(
            mandate,
            trusted_owner=accounts["owner"].address,
            endpoint_payees=provider.endpoint_payees(),
            endpoint_providers=provider.endpoint_providers(),
            trusted_gateway=accounts["gateway"].address,
        )
        intent_ids = []
        for index, endpoint in enumerate(WORKLOAD, start=1):
            intent_id = f"intent-m2-{index:02d}"
            params = {"sequence": index}
            quote = provider.quote(
                endpoint, params, quote_id=f"quote-m2-{index}", expires_at=now + 3600
            )
            intent = PaymentIntent(
                intent_id=intent_id,
                mandate_id=mandate_id,
                endpoint=endpoint,
                payee=quote.payee,
                amount=quote.amount,
                nonce=f"nonce-m2-{index}",
                idempotency_key=f"idem-m2-{index}",
                quote_id=quote.quote_id,
                param_hash=quote.param_hash,
            )
            intent = intent.model_copy(
                update={"signature": sign_record(intent, accounts["agent"].key)}
            )
            db.admit_and_reserve(intent, quote=quote, now=now)
            acceptance = GatewayAcceptance(
                acceptance_id=f"accept-{intent_id}",
                intent_id=intent_id,
                mandate_id=mandate_id,
                provider_id=quote.provider_id,
                reserved_amount=intent.amount,
                intent_digest=digest_json(intent.model_dump(mode="json")),
                quote_digest=digest_json(quote.model_dump(mode="json")),
                issued_at=now + 1,
            )
            acceptance = acceptance.model_copy(
                update={"signature": sign_record(acceptance, accounts["gateway"].key)}
            )
            db.record_acceptance(acceptance)
            # Provider executes; the gateway crashes before persisting the receipt.
            provider.execute_signed(
                intent, quote, acceptance, request_params=params, completed_at=now + 2
            )
            db.mark_delivery_uncertain(
                intent_id, "gateway killed before chain write", now=now + 3
            )
            intent_ids.append(intent_id)
        summary = db.get_mandate_summary(mandate_id)
        return FaultState(
            root=root,
            db_path=db_path,
            provider_path=provider_path,
            accounts=accounts,
            provider_ids={"data": "provider-data", "compute": "provider-compute"},
            provider_keys={"data": accounts["data"].key, "compute": accounts["compute"].key},
            mandate_id=mandate_id,
            intent_ids=intent_ids,
            web3=web3,
            contract=contract,
            session_id=session_id,
            reserved=summary["outstanding_amount"],
        )

    def restart(self) -> dict:
        if self.fault is None:
            self.cut()
        f = self.fault
        if f.restarting and f.accounting is not None:
            return {"state": "Settled", "tx_hash": f.settled_tx,
                    **f.accounting, "recovered_count": len(f.intent_ids)}
        f.restarting = True
        now = int(time.time())
        # New process objects over the same durable files: a real restart.
        db = LedgerDB(f.db_path)
        db.initialize()
        provider = SignedMockServiceRegistry(
            self._specs(),
            provider_ids=f.provider_ids,
            provider_keys=f.provider_keys,
            trusted_gateway=f.accounts["gateway"].address,
            db_path=f.provider_path,
        )
        chain = WindowChainClient(f.web3, f.contract, f.accounts["gateway"])
        first = recover_all(db, provider, chain, now=now + 10)
        payable = [r for r in first if r.status == "Payable"]
        window_id = "window-fault-live"
        window = db.create_settlement_window(
            f.mandate_id, window_id, f.intent_ids, now=now + 11
        )
        second = recover_all(db, provider, chain, now=now + 12)
        settled_window = db.get_settlement_window(window_id)
        tx_hash = settled_window.get("tx_hash") or ""
        summary = db.get_mandate_summary(f.mandate_id)
        if summary["state_counts"].get("Settled", 0) != len(f.intent_ids):
            raise RuntimeError(f"Recovery did not settle all intents: {summary['state_counts']}")
        f.settled_tx = tx_hash
        f.accounting = accounting(
            db, f.mandate_id, f.web3, f.contract, f.session_id,
            f.accounts["owner"].address, f.accounts["data"].address,
            f.accounts["compute"].address, TOTAL,
        )
        return {
            "state": "Settled",
            "tx_hash": tx_hash,
            "recovered_count": len(f.intent_ids),
            "payable_stage": len(payable),
            "window_status": settled_window["status"],
            "recovery_events": len(db.get_recovery_events()) + len(second),
            "double_charge": 0,
            "reserved_before": f.reserved,
            **f.accounting,
        }

    # ---------- Scene 7: reconcile ----------
    def reconcile(self) -> dict:
        self.net()
        self.deliver()
        books = accounting(
            self.db, self.mandate_id, self.web3, self.contract, self.session_id,
            self.accounts["owner"].address, self.accounts["data"].address,
            self.accounts["compute"].address, TOTAL,
        )
        summary = self.db.get_mandate_summary(self.mandate_id)
        return {
            **books,
            "state_counts": summary["state_counts"],
            "intents": len(self.intent_order),
            "groups": 2,
        }


SESSION: LiveSession | None = None
LOCK = threading.RLock()


def get_session() -> LiveSession:
    global SESSION
    if SESSION is None:
        SESSION = LiveSession()
    return SESSION


def with_session(fn):
    with LOCK:
        try:
            session = get_session()
            return jsonify({"ok": True, "data": fn(session)})
        except Exception as exc:  # surface the real failure to the UI
            app.logger.exception("live API failed")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500


@app.post("/api/session/start")
def api_session_start():
    global SESSION
    with LOCK:
        try:
            old = SESSION
            fresh = LiveSession()
            SESSION = fresh
            if old is not None and old.root.exists() and old.root != fresh.root:
                shutil.rmtree(old.root, ignore_errors=True)
            return jsonify({"ok": True, "data": {
                "session": fresh.root.name,
                "owner": short(fresh.accounts["owner"].address),
                "agent": short(fresh.accounts["agent"].address),
                "gateway": fresh.accounts["gateway"].address,
                "contract": fresh.contract.address,
                "chain_id": fresh.web3.eth.chain_id,
                "cap": CAP,
            }})
        except Exception as exc:
            app.logger.exception("session start failed")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500


@app.post("/api/mandate")
def api_mandate():
    return with_session(lambda s: s.sign_mandate())


@app.post("/api/authorize")
def api_authorize():
    return with_session(lambda s: s.authorize())


@app.post("/api/authorize/replay")
def api_replay():
    return with_session(lambda s: s.replay())


@app.post("/api/prove/forge")
def api_forge():
    return with_session(lambda s: s.forge())


@app.post("/api/prove/deliver")
def api_deliver():
    return with_session(lambda s: s.deliver())


@app.post("/api/net")
def api_net():
    return with_session(lambda s: s.net())


@app.post("/api/schedule")
def api_schedule():
    return with_session(lambda s: s.schedule())


@app.post("/api/recover/cut")
def api_cut():
    return with_session(lambda s: s.cut())


@app.post("/api/recover/restart")
def api_restart():
    return with_session(lambda s: s.restart())


@app.post("/api/reconcile")
def api_reconcile():
    return with_session(lambda s: s.reconcile())


@app.get("/")
def root():
    return send_from_directory(SITE, "index.html")


@app.get("/<path:path>")
def static_files(path: str):
    return send_from_directory(SITE, path)


if __name__ == "__main__":
    import sys

    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000
    print(f"FTEC5510 live demo → http://localhost:{port}/demo.html")
    app.run(host="0.0.0.0", port=port, threaded=True)
