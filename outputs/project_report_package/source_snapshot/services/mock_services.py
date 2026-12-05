"""In-process mock API providers returning verifiable delivery digests."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import sqlite3

from eth_account import Account
from eth_utils import is_same_address

from core.crypto import canonical_payload, digest_json, sign_record
from core.models import GatewayAcceptance, PaymentIntent, ServiceQuote, ServiceReceipt
from core.policy_guard import verify_acceptance_binding, verify_quote_binding


class MockServiceError(Exception):
    """Base error for mock service invocation failures."""


class ServiceDeliveryFailed(MockServiceError):
    """Raised when a simulated upstream service fails to deliver."""


@dataclass(frozen=True)
class ServiceSpec:
    endpoint: str
    provider_name: str
    price: int
    payee: str


@dataclass(frozen=True)
class DeliveryReceipt:
    intent_id: str
    mandate_id: str
    endpoint: str
    payee: str
    amount: int
    payload: dict
    digest_sha256: str


DEFAULT_PRICES: dict[str, int] = {
    "data": 2,
    "compute": 15,
}


def compute_sha256_digest(payload: dict) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    return "0x" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class MockServiceRegistry:
    """Deterministic Data ($0.02) and Compute ($0.15) service providers."""

    def __init__(self, specs: dict[str, ServiceSpec]):
        self.specs = dict(specs)

    @classmethod
    def default(cls, *, data_payee: str, compute_payee: str) -> "MockServiceRegistry":
        return cls({
            "data": ServiceSpec(
                endpoint="data",
                provider_name="MockDataProvider",
                price=DEFAULT_PRICES["data"],
                payee=data_payee,
            ),
            "compute": ServiceSpec(
                endpoint="compute",
                provider_name="MockComputeProvider",
                price=DEFAULT_PRICES["compute"],
                payee=compute_payee,
            ),
        })

    def endpoint_payees(self) -> dict[str, str]:
        return {endpoint: spec.payee for endpoint, spec in self.specs.items()}

    def execute(
        self,
        intent: PaymentIntent,
        *,
        request_params: dict | None = None,
        simulate_failure: bool = False,
    ) -> DeliveryReceipt:
        spec = self.specs.get(intent.endpoint)
        if spec is None:
            raise MockServiceError(f"Unknown endpoint: {intent.endpoint}")
        if intent.amount != spec.price:
            raise MockServiceError(
                f"Price mismatch for {intent.endpoint}: expected {spec.price}, got {intent.amount}"
            )
        if not is_same_address(intent.payee, spec.payee):
            raise MockServiceError(
                f"Payee mismatch for {intent.endpoint}: expected {spec.payee}, got {intent.payee}"
            )
        if simulate_failure:
            raise ServiceDeliveryFailed(f"Simulated delivery timeout on {intent.endpoint}")

        params = dict(request_params or {})
        if intent.endpoint == "data":
            payload = {
                "service": spec.provider_name,
                "endpoint": "data",
                "intent_id": intent.intent_id,
                "mandate_id": intent.mandate_id,
                "unit_price": spec.price,
                "params": params,
                "result": {
                    "rows": 25,
                    "source": "hk-fx-sample-feed",
                    "status": "delivered",
                },
            }
        else:
            payload = {
                "service": spec.provider_name,
                "endpoint": "compute",
                "intent_id": intent.intent_id,
                "mandate_id": intent.mandate_id,
                "unit_price": spec.price,
                "params": params,
                "result": {
                    "job_type": "batch-risk-inference",
                    "tokens_processed": 1200,
                    "status": "completed",
                },
            }

        digest = compute_sha256_digest(payload)
        return DeliveryReceipt(
            intent_id=intent.intent_id,
            mandate_id=intent.mandate_id,
            endpoint=intent.endpoint,
            payee=spec.payee,
            amount=intent.amount,
            payload=payload,
            digest_sha256=digest,
        )


class SignedMockServiceRegistry(MockServiceRegistry):
    """SQLite-backed v3 provider with signed, immutable terminal outcomes."""

    def __init__(self, specs: dict[str, ServiceSpec], *, provider_ids: dict[str, str],
                 provider_keys: dict[str, bytes], trusted_gateway: str, db_path: str | Path):
        super().__init__(specs)
        if set(specs) != set(provider_ids) or set(specs) != set(provider_keys):
            raise ValueError('Every endpoint needs a provider ID and signing key')
        self.provider_ids = dict(provider_ids)
        self.provider_keys = dict(provider_keys)
        self.trusted_gateway = trusted_gateway
        self.db_path = str(db_path)
        with self._connection() as conn:
            conn.execute('PRAGMA journal_mode = WAL')
            conn.execute('CREATE TABLE IF NOT EXISTS provider_results ('
                         'intent_id TEXT PRIMARY KEY, request_digest TEXT NOT NULL, '
                         'receipt_json TEXT NOT NULL, result_json TEXT NOT NULL)')

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def endpoint_providers(self) -> dict[str, dict[str, str]]:
        return {endpoint: {'provider_id': self.provider_ids[endpoint],
                           'signer': Account.from_key(self.provider_keys[endpoint]).address}
                for endpoint in self.specs}

    def quote(self, endpoint: str, request_params: dict, *, quote_id: str,
              expires_at: int) -> ServiceQuote:
        spec = self.specs.get(endpoint)
        if spec is None:
            raise MockServiceError(f'Unknown endpoint: {endpoint}')
        quote = ServiceQuote(
            quote_id=quote_id, provider_id=self.provider_ids[endpoint], endpoint=endpoint,
            payee=spec.payee, amount=spec.price,
            param_hash=digest_json(request_params), expires_at=expires_at,
        )
        return quote.model_copy(update={'signature': sign_record(quote, self.provider_keys[endpoint])})

    def get_status(self, intent_id: str) -> tuple[ServiceReceipt, dict] | None:
        with self._connection() as conn:
            row = conn.execute('SELECT receipt_json, result_json FROM provider_results '
                               'WHERE intent_id = ?', (intent_id,)).fetchone()
        if row is None:
            return None
        return ServiceReceipt.model_validate_json(row['receipt_json']), json.loads(row['result_json'])

    def execute_signed(self, intent: PaymentIntent, quote: ServiceQuote,
                       acceptance: GatewayAcceptance, *, request_params: dict,
                       completed_at: int, terminal_failure: bool = False,
                       lose_response: bool = False) -> tuple[ServiceReceipt, dict]:
        spec = self.specs.get(intent.endpoint)
        if spec is None:
            raise MockServiceError(f'Unknown endpoint: {intent.endpoint}')
        provider_id = self.provider_ids[intent.endpoint]
        signer = Account.from_key(self.provider_keys[intent.endpoint]).address
        if (digest_json(request_params) != intent.param_hash
                or not verify_quote_binding(
                    quote, intent, trusted_payee=spec.payee,
                    trusted_provider=signer, provider_id=provider_id,
                    now=acceptance.issued_at)
                or not verify_acceptance_binding(
                    acceptance, intent, quote, provider_id=provider_id,
                    trusted_gateway=self.trusted_gateway)
                or completed_at < acceptance.issued_at):
            raise MockServiceError('Invalid quote, parameters, or Gateway acceptance')
        request_digest = digest_json({
            'intent': canonical_payload(intent), 'quote': quote.model_dump(mode='json'),
            'acceptance': acceptance.model_dump(mode='json'), 'params': request_params,
        })
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                existing = conn.execute('SELECT * FROM provider_results WHERE intent_id = ?',
                                        (intent.intent_id,)).fetchone()
                if existing is not None:
                    if existing['request_digest'] != request_digest:
                        raise MockServiceError('Conflicting request for intent_id')
                    receipt = ServiceReceipt.model_validate_json(existing['receipt_json'])
                    result = json.loads(existing['result_json'])
                else:
                    if terminal_failure:
                        result = {'intent_id': intent.intent_id, 'status': 'failed',
                                  'reason': 'Simulated terminal failure'}
                    else:
                        result = self.execute(intent, request_params=request_params).payload
                    receipt = ServiceReceipt(
                        receipt_id=f'receipt-{intent.intent_id}', intent_id=intent.intent_id,
                        provider_id=provider_id,
                        intent_digest=acceptance.intent_digest,
                        quote_digest=acceptance.quote_digest,
                        delivery_status='FAILED' if terminal_failure else 'DELIVERED',
                        charged_amount=0 if terminal_failure else spec.price,
                        result_hash=digest_json(result), completed_at=completed_at,
                    )
                    receipt = receipt.model_copy(update={
                        'signature': sign_record(receipt, self.provider_keys[intent.endpoint])})
                    conn.execute('INSERT INTO provider_results '
                                 '(intent_id, request_digest, receipt_json, result_json) '
                                 'VALUES (?, ?, ?, ?)',
                                 (intent.intent_id, request_digest, receipt.model_dump_json(),
                                  json.dumps(result, sort_keys=True, separators=(',', ':'),
                                             ensure_ascii=True, allow_nan=False)))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        if lose_response:
            raise ServiceDeliveryFailed(f'Provider response lost for {intent.intent_id}')
        return receipt, result
