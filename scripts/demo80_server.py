"""Live backend for the implementation-plan demo (three purchases, three attacks).

Scenario follows DEMO_IMPLEMENTATION_PLAN.md:
  Data 2 + Compute 15 + Data 2 = 19
  - tamper probe rejected, never enters the main ledger
  - lost response recovered from the provider's persisted signed receipt
  - one settlement window (Data 4, Compute 15) on local Py-EVM
  - same window_id replay rejected by the contract
  - four-book reconciliation Δ 0

Run:  python3 scripts/demo80_server.py 8001  →  http://localhost:8001/demo80.html
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from eth_account import Account
from flask import Flask, jsonify, send_from_directory
from web3 import Web3
from web3.logs import DISCARD

from contracts.evm_client import (
    compile_contract,
    deploy_ledger,
    fund_account,
    transact,
    transact_signed,
)
from core.crypto import digest_json, sign_record
from core.ledger_db import LedgerDB
from core.models import AuthorizationMandate, GatewayAcceptance, PaymentIntent
from core.recovery import recover_delivery
from core.scheduled_settlement import run_scheduler_tick
from core.scheduler import GasCalibration, LSMAdaptivePolicy, LSMConfig
from services.mock_services import (
    MockServiceError,
    ServiceDeliveryFailed,
    ServiceSpec,
    SignedMockServiceRegistry,
)

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "site"

app = Flask(__name__, static_folder=None)
COMPILED = compile_contract()

CAP = 20
MAX_PER_TX = 15
WORKLOAD = ("data", "compute", "data")  # 2 + 15 + 2 = 19
TOTAL = 19

GAS = GasCalibration(
    ((1, 104_113), (2, 130_347), (5, 209_085), (10, 340_315)),
    "measured-contract-source",
)


def _keys(tag: str = "plan") -> dict[str, Account]:
    return {
        role: Account.from_key(Web3.keccak(text=f"ftec5510-{tag}-{role}"))
        for role in ("owner", "agent", "gateway", "data", "compute")
    }


def to_bytes32(text: str) -> bytes:
    return Web3.keccak(text=text)


def short(addr: str) -> str:
    return addr[:6] + "…" + addr[-4:]


class DemoSession:
    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="ftec5510-plan-"))
        self.accounts = _keys("plan")
        self.mandate_id = "mandate-plan-01"
        self.window_id: str | None = None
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
        self.web3, self.contract, _ = deploy_ledger(COMPILED)
        admin = self.web3.eth.accounts[0]
        fund_account(self.web3, admin, self.accounts["owner"].address)
        fund_account(self.web3, admin, self.accounts["gateway"].address)
        transact(self.web3, self.contract.functions.credit(self.accounts["owner"].address, CAP), admin)
        self.session_id = to_bytes32(self.mandate_id)
        transact_signed(
            self.web3,
            self.contract.functions.createSession(
                self.session_id, self.accounts["gateway"].address, CAP
            ),
            self.accounts["owner"],
        )
        self.mandate: AuthorizationMandate | None = None
        self.intents: dict[str, dict] = {}
        self.intent_order: list[str] = []
        self.delivered: dict[str, dict] = {}
        self.cache: dict[str, dict] = {}

    def _specs(self):
        return {
            "data": ServiceSpec("data", "MockDataProvider", 2, self.accounts["data"].address),
            "compute": ServiceSpec("compute", "MockComputeProvider", 15,
                                   self.accounts["compute"].address),
        }

    # ---------- helpers ----------
    def _summary(self) -> dict:
        return self.db.get_mandate_summary(self.mandate_id)

    def _payments(self) -> list[dict]:
        out = []
        for intent_id in self.intent_order:
            p = self.db.get_payment(intent_id)
            out.append({
                "intent_id": intent_id,
                "endpoint": p["endpoint"],
                "amount": p["amount"],
                "state": p["state"],
                "receipt_id": self.delivered.get(intent_id, {}).get("receipt_id", ""),
            })
        return out

    def _intent_in_ledger(self, intent_id: str) -> bool:
        with sqlite3.connect(self.root / "gateway.db") as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM payments WHERE intent_id = ?", (intent_id,)
            ).fetchone()
        return bool(row[0])

    def _provider_rows(self) -> int:
        with sqlite3.connect(self.root / "provider.db") as conn:
            return conn.execute("SELECT COUNT(*) FROM provider_results").fetchone()[0]

    def _accounting(self) -> dict:
        summary = self._summary()
        owner_debit = CAP - self.contract.functions.balances(self.accounts["owner"].address).call()
        data_credit = self.contract.functions.balances(self.accounts["data"].address).call()
        compute_credit = self.contract.functions.balances(self.accounts["compute"].address).call()
        onchain_spent = self.contract.functions.sessions(self.session_id).call()[3]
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

    # ---------- 1: mandate ----------
    def sign_mandate(self) -> dict:
        if self.mandate is not None:
            return self.cache["mandate"]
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
        self.cache["mandate"] = {
            "mandate_id": mandate.mandate_id,
            "owner": mandate.owner,
            "owner_short": short(mandate.owner),
            "agent_short": short(mandate.agent),
            "signature": mandate.signature,
            "session_cap": mandate.session_cap,
            "max_per_tx": mandate.max_per_tx,
            "endpoints": list(mandate.allowed_endpoints),
            "contract": self.contract.address,
            "chain_id": self.web3.eth.chain_id,
        }
        return self.cache["mandate"]

    # ---------- 2: three purchases ----------
    def authorize(self) -> dict:
        self.sign_mandate()
        if self.cache.get("authorize"):
            return self.cache["authorize"]
        now = int(time.time())
        for index, endpoint in enumerate(WORKLOAD, start=1):
            intent_id = f"intent-plan-{index:02d}"
            params = {"sequence": index}
            quote = self.provider.quote(
                endpoint, params, quote_id=f"quote-plan-{index}", expires_at=now + 3600
            )
            intent = PaymentIntent(
                intent_id=intent_id,
                mandate_id=self.mandate_id,
                endpoint=endpoint,
                payee=quote.payee,
                amount=quote.amount,
                nonce=f"nonce-plan-{index}",
                idempotency_key=f"idem-plan-{index}",
                quote_id=quote.quote_id,
                param_hash=quote.param_hash,
            )
            intent = intent.model_copy(
                update={"signature": sign_record(intent, self.accounts["agent"].key)}
            )
            _payment, created = self.db.admit_and_reserve(intent, quote=quote, now=now)
            if not created:
                raise RuntimeError(f"fresh intent {intent_id} was not admitted")
            self.intents[intent_id] = {"intent": intent, "quote": quote, "params": params}
            self.intent_order.append(intent_id)
        summary = self._summary()
        self.cache["authorize"] = {
            "payments": self._payments(),
            "admitted": 3,
            "reserved_total": summary["outstanding_amount"],
            "remaining": summary["remaining_budget"],
            "session_cap": CAP,
            "states": summary["state_counts"],
        }
        return self.cache["authorize"]

    # ---------- 3: deliver two normally ----------
    def deliver(self) -> dict:
        self.authorize()
        if self.cache.get("deliver"):
            return self.cache["deliver"]
        now = int(time.time())
        results = []
        for intent_id in self.intent_order[:2]:
            saved = self.intents[intent_id]
            intent: PaymentIntent = saved["intent"]
            quote = saved["quote"]
            params = saved["params"]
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
                intent, quote, acceptance, request_params=params, completed_at=now + 2
            )
            updated = self.db.record_verified_receipt(receipt, result, now=now + 3)
            self.delivered[intent_id] = {"receipt_id": receipt.receipt_id,
                                         "result_hash": receipt.result_hash}
            results.append({"intent_id": intent_id, "state": updated["state"],
                            "amount": updated["amount"], "receipt_id": receipt.receipt_id})
        summary = self._summary()
        self.cache["deliver"] = {
            "results": results,
            "payments": self._payments(),
            "payable_total": summary["state_amounts"].get("Payable", 0),
            "reserved_total": summary["outstanding_amount"],
            "states": summary["state_counts"],
        }
        return self.cache["deliver"]

    # ---------- 4: tamper probe ----------
    def tamper(self) -> dict:
        self.deliver()
        if self.cache.get("tamper"):
            return self.cache["tamper"]
        now = int(time.time())
        original = {"sequence": 1}
        attempted = {"sequence": 1, "units": 99}
        quote = self.provider.quote(
            "data", original, quote_id="quote-probe-tamper", expires_at=now + 3600
        )
        intent = PaymentIntent(
            intent_id="probe-tamper-01",
            mandate_id=self.mandate_id,
            endpoint="data",
            payee=quote.payee,
            amount=quote.amount,
            nonce="nonce-probe-tamper",
            idempotency_key="idem-probe-tamper",
            quote_id=quote.quote_id,
            param_hash=quote.param_hash,
        )
        intent = intent.model_copy(
            update={"signature": sign_record(intent, self.accounts["agent"].key)}
        )
        acceptance = GatewayAcceptance(
            acceptance_id="accept-probe-tamper",
            intent_id=intent.intent_id,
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
        rejected, reason = False, ""
        try:
            self.provider.execute_signed(
                intent, quote, acceptance, request_params=attempted, completed_at=now + 2
            )
        except MockServiceError as exc:
            rejected, reason = True, str(exc)
        except ServiceDeliveryFailed as exc:
            rejected, reason = True, str(exc)
        summary = self._summary()
        self.cache["tamper"] = {
            "probe_id": intent.intent_id,
            "signed_amount": quote.amount,
            "original_params": original,
            "attempted_params": attempted,
            "rejected": rejected,
            "reason": reason,
            "in_ledger": self._intent_in_ledger(intent.intent_id),
            "provider_rows": self._provider_rows(),
            "payments": self._payments(),
            "states": summary["state_counts"],
            "payable_total": summary["state_amounts"].get("Payable", 0),
            "reserved_total": summary["outstanding_amount"],
        }
        return self.cache["tamper"]

    # ---------- 5: lost response + recovery ----------
    def lose(self) -> dict:
        self.tamper()
        if self.cache.get("lose"):
            return self.cache["lose"]
        now = int(time.time())
        intent_id = self.intent_order[2]
        saved = self.intents[intent_id]
        intent: PaymentIntent = saved["intent"]
        quote = saved["quote"]
        params = saved["params"]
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
        error = ""
        try:
            self.provider.execute_signed(
                intent, quote, acceptance, request_params=params,
                completed_at=now + 2, lose_response=True,
            )
        except ServiceDeliveryFailed as exc:
            error = str(exc)
        payment = self.db.mark_delivery_uncertain(
            intent_id, "Gateway response lost", now=now + 3
        )
        summary = self._summary()
        self.cache["lose"] = {
            "intent_id": intent_id,
            "error": error,
            "provider_persisted": self.provider.get_status(intent_id) is not None,
            "provider_rows": self._provider_rows(),
            "payment": payment,
            "payments": self._payments(),
            "reserved_total": summary["outstanding_amount"],
            "states": summary["state_counts"],
        }
        return self.cache["lose"]

    def recover(self) -> dict:
        self.lose()
        if self.cache.get("recover"):
            return self.cache["recover"]
        intent_id = self.intent_order[2]
        now = int(time.time())
        rows_before = self._provider_rows()
        first = recover_delivery(self.db, self.provider, intent_id, now=now + 4)
        rst1 = self.db.get_payment(intent_id)
        second = recover_delivery(self.db, self.provider, intent_id, now=now + 5)
        rst2 = self.db.get_payment(intent_id)
        rows_after = self._provider_rows()
        summary = self._summary()
        self.cache["recover"] = {
            "intent_id": intent_id,
            "first": {"status": first.status, "detail": first.detail},
            "repeat": {"status": second.status, "detail": second.detail},
            "state_first": rst1["state"],
            "state_after_repeat": rst2["state"],
            "provider_rows": rows_after,
            "served_once": rows_before == rows_after,
            "payment": rst2,
            "payments": self._payments(),
            "payable_total": summary["state_amounts"].get("Payable", 0),
            "reserved_total": summary["outstanding_amount"],
            "states": summary["state_counts"],
        }
        return self.cache["recover"]

    # ---------- 6: schedule + settle ----------
    def settle(self) -> dict:
        self.recover()
        if self.cache.get("settle"):
            return self.cache["settle"]
        now = int(time.time()) + 60
        policy = LSMAdaptivePolicy(GAS, LSMConfig(target_batch_size=3))
        tick = run_scheduler_tick(
            self.db, policy, self.mandate_id, now=float(now),
            gas_multiplier=1.0, submit_window=None,
        )
        if not tick.window_id:
            raise RuntimeError(f"Scheduler did not select a window: {tick.decision.reason}")
        window = self.db.get_settlement_window(tick.window_id)
        if window["total_amount"] != TOTAL or len(window["groups"]) != 2:
            raise RuntimeError("Unexpected settlement window composition")
        payees = [Web3.to_checksum_address(g["payee"]) for g in window["groups"]]
        amounts = [g["amount"] for g in window["groups"]]
        receipt = transact_signed(
            self.web3,
            self.contract.functions.settleBatch(
                self.session_id, to_bytes32(tick.window_id), payees, amounts
            ),
            self.accounts["gateway"],
        )
        batch_events = self.contract.events.BatchSettled().process_receipt(receipt, errors=DISCARD)
        payment_events = self.contract.events.PaymentSettled().process_receipt(receipt, errors=DISCARD)
        tx_hash = Web3.to_hex(receipt.transactionHash)
        chain_receipt = {
            "status": receipt.status,
            "transaction_hash": tx_hash,
            "session_id": Web3.to_hex(self.session_id),
            "batch_id": Web3.to_hex(to_bytes32(tick.window_id)),
            "total": batch_events[0]["args"]["total"],
            "payments": [
                {"payee": e["args"]["payee"], "amount": e["args"]["amount"]}
                for e in payment_events
            ],
        }
        self.db.mark_window_submitted(tick.window_id, chain_receipt, now=now + 1)
        settled = self.db.mark_window_settled(tick.window_id, tx_hash, now=now + 2)
        self.window_id = tick.window_id
        summary = self._summary()
        self.cache["settle"] = {
            "reason": tick.decision.reason,
            "target_count": tick.decision.target_count,
            "selected": list(tick.decision.selected_ids),
            "window_id": tick.window_id,
            "groups": settled["groups"],
            "total_amount": settled["total_amount"],
            "tx_hash": tx_hash,
            "gas_used": receipt.gasUsed,
            "window_status": settled["status"],
            "data_credited": self.contract.functions.balances(
                self.accounts["data"].address).call(),
            "compute_credited": self.contract.functions.balances(
                self.accounts["compute"].address).call(),
            "payments": self._payments(),
            "states": summary["state_counts"],
        }
        return self.cache["settle"]

    # ---------- 7: replay same window + reconcile ----------
    def replay(self) -> dict:
        self.settle()
        if self.cache.get("replay"):
            return self.cache["replay"]
        assert self.window_id
        window = self.db.get_settlement_window(self.window_id)
        payees = [Web3.to_checksum_address(g["payee"]) for g in window["groups"]]
        amounts = [g["amount"] for g in window["groups"]]
        call = self.contract.functions.settleBatch(
            self.session_id, to_bytes32(self.window_id), payees, amounts
        )
        reason = ""
        try:
            call.call({"from": self.accounts["gateway"].address})
        except Exception as exc:
            reason = str(exc)
        before = self._accounting()
        tx = call.build_transaction({
            "from": self.accounts["gateway"].address,
            "nonce": self.web3.eth.get_transaction_count(self.accounts["gateway"].address),
            "gas": 1_000_000,
            "gasPrice": self.web3.eth.gas_price,
        })
        signed = self.accounts["gateway"].sign_transaction(tx)
        tx_hash = self.web3.eth.send_raw_transaction(signed.raw_transaction)
        receipt = self.web3.eth.wait_for_transaction_receipt(tx_hash)
        after = self._accounting()
        summary = self._summary()
        self.cache["replay"] = {
            "window_id": self.window_id,
            "reverted": receipt.status == 0,
            "status": receipt.status,
            "reason": "invalid or repeated batch" if "repeated" in reason or receipt.status == 0 else reason,
            "raw_reason": reason[:200],
            "before": before,
            "after": after,
            "balances_unchanged": before == after,
            "settled_unchanged": summary["settled_amount"],
            "payments": self._payments(),
            "states": summary["state_counts"],
        }
        return self.cache["replay"]

    def reconcile(self) -> dict:
        self.replay()
        books = self._accounting()
        summary = self._summary()
        window = self.db.get_settlement_window(self.window_id)
        self.cache["reconcile"] = {
            **books,
            "state_counts": summary["state_counts"],
            "total_amount": window["total_amount"],
            "groups": window["groups"],
            "window_id": self.window_id,
            "replay_blocked": self.cache["replay"]["reverted"],
            "tamper_blocked": self.cache["tamper"]["rejected"],
            "recovered_once": self.cache["recover"]["served_once"],
        }
        return self.cache["reconcile"]


SESSION: DemoSession | None = None
LOCK = threading.RLock()


def with_session(fn):
    with LOCK:
        try:
            if SESSION is None:
                raise RuntimeError("Session not started")
            return jsonify({"ok": True, "data": fn(SESSION)})
        except Exception as exc:
            app.logger.exception("plan demo API failed")
            return jsonify({"ok": False, "error": f"{type(exc).__name__}: {exc}"}), 500


@app.post("/api/session/start")
def api_session_start():
    global SESSION
    with LOCK:
        try:
            old = SESSION
            fresh = DemoSession()
            SESSION = fresh
            if old is not None and old.root.exists() and old.root != fresh.root:
                shutil.rmtree(old.root, ignore_errors=True)
            return jsonify({"ok": True, "data": {
                "session": fresh.root.name,
                "owner": short(fresh.accounts["owner"].address),
                "gateway": short(fresh.accounts["gateway"].address),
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


@app.post("/api/deliver")
def api_deliver():
    return with_session(lambda s: s.deliver())


@app.post("/api/tamper")
def api_tamper():
    return with_session(lambda s: s.tamper())


@app.post("/api/lose")
def api_lose():
    return with_session(lambda s: s.lose())


@app.post("/api/recover")
def api_recover():
    return with_session(lambda s: s.recover())


@app.post("/api/settle")
def api_settle():
    return with_session(lambda s: s.settle())


@app.post("/api/replay")
def api_replay():
    return with_session(lambda s: s.replay())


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
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8001
    print(f"FTEC5510 plan demo → http://localhost:{port}/demo80.html")
    app.run(host="0.0.0.0", port=port, threaded=True)
