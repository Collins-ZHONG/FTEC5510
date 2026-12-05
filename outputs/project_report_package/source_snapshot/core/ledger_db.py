"""Persistent authorization and atomic payment reservation on SQLite."""

from contextlib import contextmanager
import json
from pathlib import Path
import re
import sqlite3
import time
from collections.abc import Mapping, Sequence

from eth_utils import is_address, is_same_address, keccak

from core.crypto import canonical_payload, digest_json, verify_record
from core.models import AuthorizationMandate, GatewayAcceptance, PaymentIntent, ServiceQuote, ServiceReceipt
from core.netting import PayableEntry, net_payable_entries
from core.policy_guard import check_payment, verify_acceptance_binding, verify_quote_binding, verify_service_receipt
from core.scheduler import LSMDecision, PayableItem


class LedgerError(Exception):
    """Base class for rejected ledger operations."""


class PolicyRejected(LedgerError):
    pass


class BudgetExceeded(LedgerError):
    pass


class OutstandingCapExceeded(LedgerError):
    pass


class IdempotencyConflict(LedgerError):
    pass


class DuplicateIntent(LedgerError):
    pass


class InvalidStateTransition(LedgerError):
    pass


class UnknownRecord(LedgerError):
    pass


PAYMENT_TRANSITIONS: dict[str, set[str]] = {
    "Reserved": {"Payable", "DeliveryUncertain", "Cancelled"},
    "DeliveryUncertain": {"Payable", "Cancelled"},
    "Payable": {"Batched"},
    "Batched": {"Submitted", "Payable"},
    "Submitted": {"Settled", "Batched"},
    "Cancelled": set(),
    "Settled": set(),
}


class LedgerDB:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path == ':memory:':
            raise ValueError('Use a file-backed database for separate connections')

    @contextmanager
    def _connection(self):
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys = ON')
        try:
            yield conn
        finally:
            conn.close()

    def initialize(self):
        with self._connection() as conn:
            mode = conn.execute('PRAGMA journal_mode = WAL').fetchone()[0]
            if mode.lower() != 'wal':
                raise RuntimeError('SQLite WAL mode could not be enabled')
            conn.executescript(Path(__file__).with_name('schema.sql').read_text(encoding='utf-8'))
            mandate_columns = {row['name'] for row in conn.execute('PRAGMA table_info(mandates)')}
            if 'admission_cap' not in mandate_columns:
                conn.execute('ALTER TABLE mandates ADD COLUMN admission_cap INTEGER NOT NULL DEFAULT 0')
                conn.execute('UPDATE mandates SET admission_cap = session_cap')
            if 'endpoint_providers_json' not in mandate_columns:
                conn.execute('ALTER TABLE mandates ADD COLUMN endpoint_providers_json TEXT')
            if 'trusted_gateway' not in mandate_columns:
                conn.execute('ALTER TABLE mandates ADD COLUMN trusted_gateway TEXT')
            payment_columns = {row['name'] for row in conn.execute('PRAGMA table_info(payments)')}
            if 'protocol_version' not in payment_columns:
                conn.execute("ALTER TABLE payments ADD COLUMN protocol_version TEXT NOT NULL DEFAULT 'interim'")
            if 'payable_at' not in payment_columns:
                conn.execute('ALTER TABLE payments ADD COLUMN payable_at REAL')
            conn.execute(
                "UPDATE payments SET payable_at = ("
                "SELECT MIN(created_at) FROM settlement_events "
                "WHERE settlement_events.intent_id = payments.intent_id AND to_state = 'Payable') "
                "WHERE payable_at IS NULL AND state = 'Payable'"
            )
            batch_columns = {row['name'] for row in conn.execute('PRAGMA table_info(batches)')}
            if 'provider_id' not in batch_columns:
                conn.execute('ALTER TABLE batches ADD COLUMN provider_id TEXT')
            if 'provider_payee' not in batch_columns:
                conn.execute('ALTER TABLE batches ADD COLUMN provider_payee TEXT')

    def register_mandate(self, mandate: AuthorizationMandate, *, trusted_owner: str,
                         endpoint_payees: Mapping[str, str], admission_cap: int | None = None,
                         endpoint_providers: Mapping[str, Mapping[str, str]] | None = None,
                         trusted_gateway: str | None = None):
        # model_copy(update=...) can bypass Pydantic validation.
        mandate = AuthorizationMandate.model_validate(mandate.model_dump())
        if (not is_address(trusted_owner) or not is_same_address(mandate.owner, trusted_owner)
                or not verify_record(mandate, trusted_owner)):
            raise PolicyRejected('INVALID_AUTHORIZATION')
        payees = dict(endpoint_payees)
        effective_admission_cap = mandate.session_cap if admission_cap is None else admission_cap
        if (type(effective_admission_cap) is not int or effective_admission_cap <= 0
                or effective_admission_cap > mandate.session_cap):
            raise ValueError('admission_cap must be a positive integer no greater than session_cap')
        if (set(payees) != set(mandate.allowed_endpoints)
                or any(not isinstance(address, str) or not is_address(address) for address in payees.values())):
            raise ValueError('Each allowed endpoint must have a trusted payee')
        if (endpoint_providers is None) != (trusted_gateway is None):
            raise ValueError('v3 requires both endpoint_providers and trusted_gateway')
        providers = None
        if endpoint_providers is not None:
            providers = {endpoint: dict(config) for endpoint, config in endpoint_providers.items()}
            if (not is_address(trusted_gateway) or set(providers) != set(payees)
                    or any(set(config) != {'provider_id', 'signer'}
                           or not isinstance(config['provider_id'], str)
                           or not config['provider_id'].strip()
                           or not isinstance(config['signer'], str)
                           or not is_address(config['signer']) for config in providers.values())):
                raise ValueError('Each endpoint needs a trusted provider ID and signing address')
        with self._connection() as conn:
            conn.execute('INSERT INTO mandates (mandate_id, mandate_json, trusted_owner, '
                         'endpoint_payees_json, endpoint_providers_json, trusted_gateway, '
                         'session_cap, admission_cap, expires_at) '
                         'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                         (mandate.mandate_id, mandate.model_dump_json(), trusted_owner,
                          json.dumps(payees, sort_keys=True),
                          json.dumps(providers, sort_keys=True) if providers is not None else None,
                          trusted_gateway, mandate.session_cap,
                          effective_admission_cap, mandate.expires_at))

    def revoke_mandate(self, mandate_id: str):
        with self._connection() as conn:
            cursor = conn.execute('UPDATE mandates SET revoked = 1 WHERE mandate_id = ?', (mandate_id,))
            if cursor.rowcount != 1:
                raise KeyError(mandate_id)

    def admit_and_reserve(self, intent: PaymentIntent, *, quote: ServiceQuote | None = None,
                          now: int | None = None) -> tuple[dict, bool]:
        """Return (payment, created); policy and budget checks share the write lock."""
        intent = PaymentIntent.model_validate(intent.model_dump())
        if quote is not None:
            quote = ServiceQuote.model_validate(quote.model_dump())
        payload = canonical_payload(intent)
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                row = conn.execute('SELECT * FROM mandates WHERE mandate_id = ?',
                                   (intent.mandate_id,)).fetchone()
                if row is None:
                    raise PolicyRejected('UNKNOWN_MANDATE')
                mandate = AuthorizationMandate.model_validate_json(row['mandate_json'])
                if not verify_record(intent, mandate.agent):
                    raise PolicyRejected('INVALID_INTENT_SIGNATURE')
                is_v3 = row['endpoint_providers_json'] is not None
                if is_v3 and quote is None:
                    raise PolicyRejected('QUOTE_REQUIRED')
                if not is_v3 and quote is not None:
                    raise PolicyRejected('UNEXPECTED_QUOTE')

                existing = conn.execute('SELECT * FROM payments WHERE idempotency_key = ?',
                                        (intent.idempotency_key,)).fetchone()
                if existing:
                    if existing['request_payload'] != payload:
                        raise IdempotencyConflict('Idempotency key already used for another request')
                    if is_v3:
                        saved = conn.execute('SELECT quote_json FROM payment_evidence WHERE intent_id = ?',
                                             (intent.intent_id,)).fetchone()
                        if saved is None or saved['quote_json'] != quote.model_dump_json():
                            raise IdempotencyConflict('Quote differs from the admitted request')
                    conn.commit()
                    return dict(existing), False
                if conn.execute('SELECT 1 FROM payments WHERE intent_id = ?', (intent.intent_id,)).fetchone():
                    raise DuplicateIntent(intent.intent_id)

                current_time = int(time.time()) if now is None else now
                decision = check_payment(mandate, intent, trusted_owner=row['trusted_owner'],
                                         endpoint_payees=json.loads(row['endpoint_payees_json']),
                                         revoked_mandate_ids={row['mandate_id']} if row['revoked'] else set(),
                                         now=current_time)
                if not decision.allowed:
                    raise PolicyRejected(decision.code.value)
                if is_v3:
                    config = json.loads(row['endpoint_providers_json']).get(intent.endpoint)
                    payee = json.loads(row['endpoint_payees_json'])[intent.endpoint]
                    if (not intent.quote_id or not intent.param_hash or config is None
                            or not verify_quote_binding(
                                quote, intent, trusted_payee=payee, now=current_time,
                                trusted_provider=config['signer'], provider_id=config['provider_id'])):
                        raise PolicyRejected('INVALID_QUOTE')
                used = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM payments "
                                    "WHERE mandate_id = ? AND state != 'Cancelled'",
                                    (intent.mandate_id,)).fetchone()[0]
                if used + intent.amount > row['session_cap']:
                    raise BudgetExceeded('Session budget exceeded')
                outstanding = conn.execute(
                    "SELECT COALESCE(SUM(amount), 0) FROM payments "
                    "WHERE mandate_id = ? AND state IN "
                    "('Reserved', 'DeliveryUncertain', 'Payable', 'Batched', 'Submitted')",
                    (intent.mandate_id,),
                ).fetchone()[0]
                if outstanding + intent.amount > row['admission_cap']:
                    raise OutstandingCapExceeded('Outstanding admission cap exceeded')
                conn.execute('INSERT INTO payments (intent_id, mandate_id, idempotency_key, request_payload, '
                             'endpoint, payee, amount, state, created_at, protocol_version) '
                             'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                             (intent.intent_id, intent.mandate_id, intent.idempotency_key, payload,
                              intent.endpoint, intent.payee, intent.amount, 'Reserved', current_time,
                              'v3' if is_v3 else 'interim'))
                if is_v3:
                    conn.execute('INSERT INTO payment_evidence (intent_id, intent_json, quote_json) '
                                 'VALUES (?, ?, ?)',
                                 (intent.intent_id, intent.model_dump_json(), quote.model_dump_json()))
                conn.execute('INSERT INTO settlement_events (intent_id, from_state, to_state, reason, created_at) '
                             'VALUES (?, NULL, ?, ?, ?)',
                             (intent.intent_id, 'Reserved', 'Admitted', current_time))
                payment = conn.execute('SELECT * FROM payments WHERE intent_id = ?', (intent.intent_id,)).fetchone()
                conn.commit()
                return dict(payment), True
            except Exception:
                conn.rollback()
                raise

    @staticmethod
    def _transition_payment(
        conn: sqlite3.Connection,
        intent_id: str,
        to_state: str,
        reason: str,
        current_time: int,
        *,
        batch_id: str | None = None,
        clear_batch: bool = False,
    ) -> dict:
        row = conn.execute('SELECT * FROM payments WHERE intent_id = ?', (intent_id,)).fetchone()
        if row is None:
            raise UnknownRecord(intent_id)
        from_state = row['state']
        if to_state not in PAYMENT_TRANSITIONS.get(from_state, set()):
            raise InvalidStateTransition(
                f'Cannot transition payment {intent_id} from {from_state} to {to_state}'
            )
        if clear_batch:
            conn.execute(
                'UPDATE payments SET state = ?, batch_id = NULL WHERE intent_id = ?',
                (to_state, intent_id),
            )
        elif batch_id is not None:
            conn.execute(
                'UPDATE payments SET state = ?, batch_id = ? WHERE intent_id = ?',
                (to_state, batch_id, intent_id),
            )
        elif to_state == 'Payable':
            conn.execute(
                'UPDATE payments SET state = ?, payable_at = ? WHERE intent_id = ?',
                (to_state, current_time, intent_id),
            )
        else:
            conn.execute(
                'UPDATE payments SET state = ? WHERE intent_id = ?',
                (to_state, intent_id),
            )
        conn.execute(
            'INSERT INTO settlement_events (intent_id, from_state, to_state, reason, created_at) '
            'VALUES (?, ?, ?, ?, ?)',
            (intent_id, from_state, to_state, reason, current_time),
        )
        updated = conn.execute('SELECT * FROM payments WHERE intent_id = ?', (intent_id,)).fetchone()
        return dict(updated)

    def mark_payable(
        self, intent_id: str, delivery_digest: str, *, now: int | None = None
    ) -> dict:
        """Transition a Reserved/DeliveryUncertain payment to Payable after verified delivery."""
        if not isinstance(delivery_digest, str) or not delivery_digest.strip():
            raise ValueError('delivery_digest must be non-empty')
        current_time = int(time.time()) if now is None else now
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                row = conn.execute('SELECT protocol_version FROM payments WHERE intent_id = ?',
                                   (intent_id,)).fetchone()
                if row is None:
                    raise UnknownRecord(intent_id)
                if row['protocol_version'] == 'v3':
                    raise PolicyRejected('VERIFIED_RECEIPT_REQUIRED')
                payment = self._transition_payment(
                    conn,
                    intent_id,
                    'Payable',
                    f'Delivered:{delivery_digest.strip()}',
                    current_time,
                )
                conn.commit()
                return payment
            except Exception:
                conn.rollback()
                raise

    def mark_delivery_uncertain(
        self, intent_id: str, reason: str = 'DeliveryUncertain', *, now: int | None = None
    ) -> dict:
        """Transition a Reserved payment to DeliveryUncertain while keeping budget locked."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('reason must be non-empty')
        current_time = int(time.time()) if now is None else now
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                payment = self._transition_payment(
                    conn,
                    intent_id,
                    'DeliveryUncertain',
                    reason.strip(),
                    current_time,
                )
                conn.commit()
                return payment
            except Exception:
                conn.rollback()
                raise

    def cancel_payment(
        self, intent_id: str, reason: str = 'Cancelled', *, now: int | None = None
    ) -> dict:
        """Cancel a Reserved/DeliveryUncertain payment and release its reserved budget."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('reason must be non-empty')
        current_time = int(time.time()) if now is None else now
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                row = conn.execute('SELECT protocol_version FROM payments WHERE intent_id = ?',
                                   (intent_id,)).fetchone()
                if row is None:
                    raise UnknownRecord(intent_id)
                if row['protocol_version'] == 'v3':
                    raise PolicyRejected('VERIFIED_FAILURE_REQUIRED')
                payment = self._transition_payment(
                    conn,
                    intent_id,
                    'Cancelled',
                    reason.strip(),
                    current_time,
                    clear_batch=True,
                )
                conn.commit()
                return payment
            except Exception:
                conn.rollback()
                raise

    def record_acceptance(self, acceptance: GatewayAcceptance) -> dict:
        """Persist a Gateway-signed acceptance before dispatching a v3 request."""
        acceptance = GatewayAcceptance.model_validate(acceptance.model_dump())
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                row = conn.execute(
                    'SELECT p.*, m.endpoint_providers_json, m.trusted_gateway, '
                    'e.intent_json, e.quote_json, e.acceptance_json FROM payments p '
                    'JOIN mandates m ON m.mandate_id = p.mandate_id '
                    'LEFT JOIN payment_evidence e ON e.intent_id = p.intent_id '
                    'WHERE p.intent_id = ?', (acceptance.intent_id,),
                ).fetchone()
                if row is None:
                    raise UnknownRecord(acceptance.intent_id)
                if row['protocol_version'] != 'v3':
                    raise PolicyRejected('V3_PAYMENT_REQUIRED')
                if row['acceptance_json'] is not None:
                    if row['acceptance_json'] != acceptance.model_dump_json():
                        raise IdempotencyConflict('Conflicting acceptance')
                    conn.commit()
                    return self.get_payment_evidence(acceptance.intent_id)
                if row['state'] not in {'Reserved', 'DeliveryUncertain'}:
                    raise InvalidStateTransition('Payment is no longer awaiting delivery')
                intent = PaymentIntent.model_validate_json(row['intent_json'])
                quote = ServiceQuote.model_validate_json(row['quote_json'])
                config = json.loads(row['endpoint_providers_json'])[row['endpoint']]
                if (acceptance.issued_at < row['created_at']
                        or acceptance.issued_at >= quote.expires_at
                        or not verify_acceptance_binding(
                            acceptance, intent, quote, provider_id=config['provider_id'],
                            trusted_gateway=row['trusted_gateway'])):
                    raise PolicyRejected('INVALID_ACCEPTANCE')
                conn.execute('UPDATE payment_evidence SET acceptance_json = ? WHERE intent_id = ?',
                             (acceptance.model_dump_json(), acceptance.intent_id))
                conn.commit()
                return self.get_payment_evidence(acceptance.intent_id)
            except Exception:
                conn.rollback()
                raise

    def record_verified_receipt(self, receipt: ServiceReceipt, result: object,
                                *, now: int | None = None) -> dict:
        """Verify and persist a terminal result together with its payment transition."""
        receipt = ServiceReceipt.model_validate(receipt.model_dump())
        try:
            result_digest = digest_json(result)
            result_json = json.dumps(result, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=True, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise PolicyRejected('INVALID_RESULT') from exc
        current_time = int(time.time()) if now is None else now
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                row = conn.execute(
                    'SELECT p.*, m.endpoint_providers_json, m.trusted_gateway, '
                    'e.intent_json, e.quote_json, e.acceptance_json, e.receipt_json, '
                    'e.result_json FROM payments p JOIN mandates m ON m.mandate_id = p.mandate_id '
                    'LEFT JOIN payment_evidence e ON e.intent_id = p.intent_id '
                    'WHERE p.intent_id = ?', (receipt.intent_id,),
                ).fetchone()
                if row is None:
                    raise UnknownRecord(receipt.intent_id)
                if row['protocol_version'] != 'v3' or row['acceptance_json'] is None:
                    raise PolicyRejected('ACCEPTANCE_REQUIRED')
                if row['receipt_json'] is not None:
                    if (row['receipt_json'] != receipt.model_dump_json()
                            or row['result_json'] != result_json):
                        raise IdempotencyConflict('Conflicting terminal receipt')
                    conn.commit()
                    return self.get_payment(receipt.intent_id)
                acceptance = GatewayAcceptance.model_validate_json(row['acceptance_json'])
                intent = PaymentIntent.model_validate_json(row['intent_json'])
                quote = ServiceQuote.model_validate_json(row['quote_json'])
                config = json.loads(row['endpoint_providers_json'])[row['endpoint']]
                if (receipt.completed_at < acceptance.issued_at
                        or not verify_acceptance_binding(
                            acceptance, intent, quote, provider_id=config['provider_id'],
                            trusted_gateway=row['trusted_gateway'])
                        or receipt.result_hash != result_digest
                        or not verify_service_receipt(
                            receipt, acceptance, trusted_provider=config['signer'])):
                    raise PolicyRejected('INVALID_RECEIPT')
                target = 'Payable' if receipt.delivery_status == 'DELIVERED' else 'Cancelled'
                updated = self._transition_payment(
                    conn, receipt.intent_id, target,
                    f'{receipt.delivery_status}:{result_digest}', current_time,
                    clear_batch=target == 'Cancelled')
                conn.execute('UPDATE payment_evidence SET receipt_json = ?, result_json = ?, '
                             'result_digest = ? WHERE intent_id = ?',
                             (receipt.model_dump_json(), result_json, result_digest, receipt.intent_id))
                conn.commit()
                return updated
            except Exception:
                conn.rollback()
                raise

    def create_batch(
        self,
        mandate_id: str,
        batch_id: str,
        intent_ids: Sequence[str],
        records_digest: str,
        *,
        provider_id: str | None = None,
        now: int | None = None,
    ) -> dict:
        """Group Payable payments under one mandate into a settlement batch."""
        if not isinstance(batch_id, str) or not batch_id.strip():
            raise ValueError('batch_id must be non-empty')
        if not isinstance(records_digest, str) or not records_digest.strip():
            raise ValueError('records_digest must be non-empty')
        if not intent_ids or len(set(intent_ids)) != len(intent_ids):
            raise ValueError('intent_ids must be non-empty and unique')
        current_time = int(time.time()) if now is None else now
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                if not conn.execute('SELECT 1 FROM mandates WHERE mandate_id = ?', (mandate_id,)).fetchone():
                    raise UnknownRecord(mandate_id)
                if conn.execute('SELECT 1 FROM batches WHERE batch_id = ?', (batch_id,)).fetchone():
                    raise InvalidStateTransition(f'Batch already exists: {batch_id}')
                rows = []
                for intent_id in intent_ids:
                    row = conn.execute(
                        'SELECT * FROM payments WHERE intent_id = ?', (intent_id,)
                    ).fetchone()
                    if row is None:
                        raise UnknownRecord(intent_id)
                    if row['mandate_id'] != mandate_id:
                        raise PolicyRejected('MANDATE_MISMATCH')
                    if conn.execute('SELECT 1 FROM window_items WHERE intent_id = ?',
                                    (intent_id,)).fetchone():
                        raise PolicyRejected('ALREADY_ASSIGNED_TO_WINDOW')
                    if row['state'] != 'Payable':
                        raise InvalidStateTransition(
                            f'Payment {intent_id} must be Payable, got {row["state"]}'
                        )
                    if row['protocol_version'] == 'v3':
                        if provider_id is None:
                            raise PolicyRejected('VERIFIED_RECEIPT_REQUIRED')
                        entry = self._verified_payable_entry(conn, row)
                        if entry.provider_id != provider_id:
                            raise PolicyRejected('PROVIDER_MISMATCH')
                    rows.append(row)
                total_amount = sum(int(row['amount']) for row in rows)
                endpoints = {row['endpoint'] for row in rows}
                payees = {row['payee'].lower() for row in rows}
                if provider_id is not None and len(payees) != 1:
                    raise PolicyRejected('MIXED_PROVIDER_BATCH')
                resolved_provider_id = provider_id or (
                    next(iter(endpoints)) if len(endpoints) == 1 and len(payees) == 1 else None
                )
                resolved_provider_payee = rows[0]['payee'] if len(payees) == 1 else None
                conn.execute(
                    'INSERT INTO batches (batch_id, mandate_id, total_amount, status, records_digest, '
                    'provider_id, provider_payee, tx_hash) VALUES (?, ?, ?, ?, ?, ?, ?, NULL)',
                    (batch_id, mandate_id, total_amount, 'Batched', records_digest.strip(),
                     resolved_provider_id, resolved_provider_payee),
                )
                for intent_id in intent_ids:
                    self._transition_payment(
                        conn,
                        intent_id,
                        'Batched',
                        f'Batched:{batch_id}',
                        current_time,
                        batch_id=batch_id,
                    )
                batch = conn.execute(
                    'SELECT * FROM batches WHERE batch_id = ?', (batch_id,)
                ).fetchone()
                conn.commit()
                return dict(batch)
            except Exception:
                conn.rollback()
                raise

    @staticmethod
    def _verified_payable_entry(conn: sqlite3.Connection, row: sqlite3.Row) -> PayableEntry:
        if row['state'] != 'Payable' or row['protocol_version'] != 'v3':
            raise PolicyRejected('V3_PAYABLE_REQUIRED')
        mandate_row = conn.execute('SELECT * FROM mandates WHERE mandate_id = ?',
                                   (row['mandate_id'],)).fetchone()
        evidence = conn.execute('SELECT * FROM payment_evidence WHERE intent_id = ?',
                                (row['intent_id'],)).fetchone()
        if evidence is None or any(evidence[key] is None for key in
                                   ('intent_json', 'quote_json', 'acceptance_json',
                                    'receipt_json', 'result_json', 'result_digest')):
            raise PolicyRejected('VERIFIED_RECEIPT_REQUIRED')
        mandate = AuthorizationMandate.model_validate_json(mandate_row['mandate_json'])
        intent = PaymentIntent.model_validate_json(evidence['intent_json'])
        quote = ServiceQuote.model_validate_json(evidence['quote_json'])
        acceptance = GatewayAcceptance.model_validate_json(evidence['acceptance_json'])
        receipt = ServiceReceipt.model_validate_json(evidence['receipt_json'])
        config = json.loads(mandate_row['endpoint_providers_json'])[row['endpoint']]
        trusted_payee = json.loads(mandate_row['endpoint_payees_json'])[row['endpoint']]
        result = json.loads(evidence['result_json'])
        if (canonical_payload(intent) != row['request_payload']
                or not is_same_address(mandate.owner, mandate_row['trusted_owner'])
                or not verify_record(mandate, mandate_row['trusted_owner'])
                or intent.intent_id != row['intent_id'] or intent.mandate_id != row['mandate_id']
                or intent.endpoint != row['endpoint'] or intent.amount != row['amount']
                or not is_same_address(intent.payee, row['payee'])
                or not verify_record(intent, mandate.agent)
                or not verify_quote_binding(
                    quote, intent, trusted_payee=trusted_payee, now=row['created_at'],
                    trusted_provider=config['signer'], provider_id=config['provider_id'])
                or not verify_acceptance_binding(
                    acceptance, intent, quote, provider_id=config['provider_id'],
                    trusted_gateway=mandate_row['trusted_gateway'])
                or acceptance.issued_at < row['created_at']
                or acceptance.issued_at >= quote.expires_at
                or not verify_service_receipt(
                    receipt, acceptance, trusted_provider=config['signer'])
                or receipt.completed_at < acceptance.issued_at
                or receipt.delivery_status != 'DELIVERED'
                or receipt.result_hash != digest_json(result)
                or evidence['result_digest'] != receipt.result_hash):
            raise PolicyRejected('INVALID_PAYMENT_EVIDENCE')
        return PayableEntry(
            intent_id=row['intent_id'], mandate_id=row['mandate_id'],
            provider_id=config['provider_id'], payee=row['payee'], amount=row['amount'],
            receipt_hash=digest_json(receipt.model_dump(mode='json')),
            verified_receipt=True,
        )

    def create_settlement_window(self, mandate_id: str, window_id: str,
                                 intent_ids: Sequence[str], *, now: int | None = None) -> dict:
        """Atomically bind verified payables to one multi-payee on-chain call."""
        if not window_id or not intent_ids or len(set(intent_ids)) != len(intent_ids):
            raise ValueError('window_id and unique intent_ids are required')
        current_time = int(time.time()) if now is None else now
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                existing = conn.execute('SELECT * FROM settlement_windows WHERE window_id = ?',
                                        (window_id,)).fetchone()
                if existing is not None:
                    stored_ids = {row['intent_id'] for row in conn.execute(
                        'SELECT intent_id FROM window_items WHERE window_id = ?', (window_id,))}
                    if existing['mandate_id'] != mandate_id or stored_ids != set(intent_ids):
                        raise IdempotencyConflict('Window ID already assigned to another selection')
                    conn.commit()
                    return self.get_settlement_window(window_id)
                if not conn.execute('SELECT 1 FROM mandates WHERE mandate_id = ?',
                                    (mandate_id,)).fetchone():
                    raise UnknownRecord(mandate_id)
                entries = []
                for intent_id in intent_ids:
                    row = conn.execute('SELECT * FROM payments WHERE intent_id = ?',
                                       (intent_id,)).fetchone()
                    if row is None:
                        raise UnknownRecord(intent_id)
                    if row['mandate_id'] != mandate_id:
                        raise PolicyRejected('MANDATE_MISMATCH')
                    if row['batch_id'] is not None or conn.execute(
                            'SELECT 1 FROM window_items WHERE intent_id = ?',
                            (intent_id,)).fetchone():
                        raise PolicyRejected('ALREADY_BATCHED')
                    entries.append(self._verified_payable_entry(conn, row))
                net = net_payable_entries(window_id, mandate_id, entries)
                conn.execute('INSERT INTO settlement_windows '
                             '(window_id, mandate_id, records_digest, total_amount, status) '
                             'VALUES (?, ?, ?, ?, ?)',
                             (window_id, mandate_id, net.records_digest, net.total_amount, 'Batched'))
                for group in net.groups:
                    conn.execute('INSERT INTO window_groups '
                                 '(window_id, payee, amount, event_index) VALUES (?, ?, ?, ?)',
                                 (window_id, group['payee'], group['amount'], group['event_index']))
                subgroups: dict[tuple[str, str], list[dict]] = {}
                for item in net.items:
                    subgroups.setdefault((item['provider_id'], item['payee']), []).append(item)
                for index, ((provider_id, payee), items) in enumerate(sorted(subgroups.items())):
                    batch_id = f'{window_id}:sub:{index}'
                    subset_digest = digest_json({'version': 'v3-window-sub-batch-1',
                                                 'window_id': window_id, 'items': items})
                    conn.execute('INSERT INTO batches '
                                 '(batch_id, mandate_id, total_amount, status, records_digest, '
                                 'provider_id, provider_payee) VALUES (?, ?, ?, ?, ?, ?, ?)',
                                 (batch_id, mandate_id, sum(item['amount'] for item in items),
                                  'Batched', subset_digest, provider_id, payee))
                    conn.execute('INSERT INTO window_batches (window_id, batch_id) VALUES (?, ?)',
                                 (window_id, batch_id))
                    for item in items:
                        conn.execute('INSERT INTO window_items '
                                     '(intent_id, window_id, batch_id, provider_id, payee, amount, receipt_hash) '
                                     'VALUES (?, ?, ?, ?, ?, ?, ?)',
                                     (item['intent_id'], window_id, batch_id, provider_id,
                                      payee, item['amount'], item['receipt_hash']))
                        self._transition_payment(conn, item['intent_id'], 'Batched',
                                                 f'Window:{window_id}', current_time,
                                                 batch_id=batch_id)
                conn.commit()
                return self.get_settlement_window(window_id)
            except Exception:
                conn.rollback()
                raise

    def get_settlement_window(self, window_id: str) -> dict:
        with self._connection() as conn:
            row = conn.execute('SELECT w.*, m.mandate_json FROM settlement_windows w '
                               'JOIN mandates m ON m.mandate_id = w.mandate_id '
                               'WHERE w.window_id = ?',
                               (window_id,)).fetchone()
            if row is None:
                raise UnknownRecord(window_id)
            result = dict(row)
            mandate = AuthorizationMandate.model_validate_json(result.pop('mandate_json'))
            result['owner'] = mandate.owner
            result['session_cap'] = mandate.session_cap
            result['groups'] = [dict(item) for item in conn.execute(
                'SELECT * FROM window_groups WHERE window_id = ? ORDER BY event_index',
                (window_id,))]
            result['items'] = [dict(item) for item in conn.execute(
                'SELECT * FROM window_items WHERE window_id = ? ORDER BY intent_id',
                (window_id,))]
            result['batches'] = [dict(item) for item in conn.execute(
                'SELECT b.* FROM batches b JOIN window_batches w ON w.batch_id = b.batch_id '
                'WHERE w.window_id = ? ORDER BY b.batch_id', (window_id,))]
            return result

    def list_recovery_candidates(self) -> dict[str, list[dict]]:
        """Return v3 deliveries dispatched before a possible Gateway crash."""
        with self._connection() as conn:
            deliveries = [dict(row) for row in conn.execute(
                "SELECT p.intent_id, p.mandate_id, p.endpoint, p.amount, p.state "
                "FROM payments p JOIN payment_evidence e ON e.intent_id = p.intent_id "
                "WHERE p.protocol_version = 'v3' "
                "AND p.state IN ('Reserved', 'DeliveryUncertain') "
                "AND e.acceptance_json IS NOT NULL "
                "ORDER BY p.created_at, p.intent_id")]
            windows = [dict(row) for row in conn.execute(
                "SELECT * FROM settlement_windows WHERE status IN ('Batched', 'Submitted') "
                "ORDER BY window_id")]
            return {'deliveries': deliveries, 'windows': windows}

    def claim_recovery(self, record_key: str, holder: str, *, now: int,
                       lease_seconds: int = 30) -> bool:
        if not record_key or not holder or lease_seconds <= 0:
            raise ValueError('Invalid recovery claim')
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                conn.execute('DELETE FROM recovery_claims WHERE record_key = ? AND expires_at <= ?',
                             (record_key, now))
                cursor = conn.execute(
                    'INSERT OR IGNORE INTO recovery_claims (record_key, holder, expires_at) '
                    'VALUES (?, ?, ?)', (record_key, holder, now + lease_seconds))
                conn.commit()
                return cursor.rowcount == 1
            except Exception:
                conn.rollback()
                raise

    def release_recovery(self, record_key: str, holder: str) -> None:
        with self._connection() as conn:
            conn.execute('DELETE FROM recovery_claims WHERE record_key = ? AND holder = ?',
                         (record_key, holder))

    def record_recovery_event(self, record_key: str, action: str, outcome: str,
                              detail: Mapping, *, now: int) -> dict:
        with self._connection() as conn:
            cursor = conn.execute(
                'INSERT INTO recovery_events (record_key, action, outcome, detail_json, created_at) '
                'VALUES (?, ?, ?, ?, ?)',
                (record_key, action, outcome,
                 json.dumps(dict(detail), sort_keys=True, separators=(',', ':'),
                            ensure_ascii=True), now))
            return {'event_id': cursor.lastrowid, 'record_key': record_key,
                    'action': action, 'outcome': outcome, 'detail': dict(detail), 'created_at': now}

    def get_recovery_events(self) -> list[dict]:
        with self._connection() as conn:
            rows = [dict(row) for row in conn.execute(
                'SELECT * FROM recovery_events ORDER BY event_id')]
        for row in rows:
            row['detail'] = json.loads(row.pop('detail_json'))
        return rows

    def get_window_attempts(self, window_id: str) -> list[dict]:
        with self._connection() as conn:
            return [dict(row) for row in conn.execute(
                'SELECT * FROM window_tx_attempts WHERE window_id = ? ORDER BY attempt_no',
                (window_id,))]

    def record_window_attempt(self, window_id: str, attempt: Mapping,
                              *, now: int) -> dict:
        """Persist signed transaction identity before any broadcast."""
        required = {'tx_hash', 'chain_id', 'contract_address', 'gateway_address',
                    'nonce', 'raw_tx'}
        if not required <= set(attempt):
            raise ValueError('Incomplete transaction attempt')
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                window = conn.execute('SELECT status FROM settlement_windows WHERE window_id = ?',
                                      (window_id,)).fetchone()
                if window is None:
                    raise UnknownRecord(window_id)
                if window['status'] != 'Batched':
                    raise InvalidStateTransition('Only Batched windows may prepare a transaction')
                latest = conn.execute(
                    'SELECT * FROM window_tx_attempts WHERE window_id = ? ORDER BY attempt_no DESC LIMIT 1',
                    (window_id,)).fetchone()
                if latest is not None and latest['status'] != 'Failed':
                    if latest['tx_hash'] != attempt['tx_hash']:
                        raise IdempotencyConflict('An unresolved transaction already exists')
                    conn.commit()
                    return dict(latest)
                number = 1 if latest is None else latest['attempt_no'] + 1
                conn.execute(
                    'INSERT INTO window_tx_attempts '
                    '(tx_hash, window_id, attempt_no, chain_id, contract_address, '
                    'gateway_address, nonce, raw_tx, status, created_at) '
                    'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (attempt['tx_hash'], window_id, number, attempt['chain_id'],
                     attempt['contract_address'], attempt['gateway_address'],
                     attempt['nonce'], attempt['raw_tx'], 'Prepared', now))
                row = conn.execute('SELECT * FROM window_tx_attempts WHERE tx_hash = ?',
                                   (attempt['tx_hash'],)).fetchone()
                conn.commit()
                return dict(row)
            except Exception:
                conn.rollback()
                raise

    def update_window_attempt(self, tx_hash: str, status: str,
                              *, error: str | None = None) -> dict:
        if status not in {'Broadcast', 'Pending', 'Failed', 'Confirmed'}:
            raise ValueError('Invalid attempt status')
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                row = conn.execute('SELECT * FROM window_tx_attempts WHERE tx_hash = ?',
                                   (tx_hash,)).fetchone()
                if row is None:
                    raise UnknownRecord(tx_hash)
                if row['status'] == 'Confirmed' and status != 'Confirmed':
                    raise InvalidStateTransition('Confirmed attempt is terminal')
                conn.execute('UPDATE window_tx_attempts SET status = ?, error = ? '
                             'WHERE tx_hash = ?', (status, error, tx_hash))
                updated = conn.execute('SELECT * FROM window_tx_attempts WHERE tx_hash = ?',
                                       (tx_hash,)).fetchone()
                conn.commit()
                return dict(updated)
            except Exception:
                conn.rollback()
                raise

    def mark_window_submitted(self, window_id: str, chain_receipt: Mapping,
                              *, now: int | None = None) -> dict:
        """Bind a successful chain receipt and its aggregate events to a window."""
        if not isinstance(chain_receipt, Mapping):
            raise ValueError('chain_receipt must be a mapping')
        try:
            receipt_json = json.dumps(dict(chain_receipt), sort_keys=True, separators=(',', ':'),
                                      ensure_ascii=True, allow_nan=False)
            receipt = json.loads(receipt_json)
            tx_hash = receipt['transaction_hash']
        except (TypeError, ValueError, KeyError) as exc:
            raise ValueError('Invalid chain receipt') from exc
        if not isinstance(tx_hash, str) or not re.fullmatch(r'0x[0-9a-fA-F]{64}', tx_hash):
            raise ValueError('Invalid transaction hash')
        current_time = int(time.time()) if now is None else now
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                window = conn.execute('SELECT * FROM settlement_windows WHERE window_id = ?',
                                      (window_id,)).fetchone()
                if window is None:
                    raise UnknownRecord(window_id)
                if window['status'] != 'Batched':
                    if window['chain_receipt_json'] == receipt_json:
                        conn.commit()
                        return self.get_settlement_window(window_id)
                    raise InvalidStateTransition('Window already submitted with another receipt')
                attempt = conn.execute(
                    'SELECT tx_hash, status FROM window_tx_attempts WHERE window_id = ? '
                    'ORDER BY attempt_no DESC LIMIT 1', (window_id,)).fetchone()
                if attempt is not None and (attempt['status'] != 'Confirmed'
                                            or attempt['tx_hash'].lower() != tx_hash.lower()):
                    raise PolicyRejected('UNVERIFIED_CHAIN_ATTEMPT')
                groups = conn.execute('SELECT * FROM window_groups WHERE window_id = ? '
                                      'ORDER BY event_index', (window_id,)).fetchall()
                events = receipt.get('payments')
                expected_session = '0x' + keccak(text=window['mandate_id']).hex()
                expected_batch = '0x' + keccak(text=window_id).hex()
                if (type(receipt.get('status')) is not int or receipt['status'] != 1
                        or receipt.get('session_id') != expected_session
                        or receipt.get('batch_id') != expected_batch
                        or type(receipt.get('total')) is not int
                        or receipt['total'] != window['total_amount']
                        or not isinstance(events, list) or len(events) != len(groups)):
                    raise PolicyRejected('CHAIN_RECEIPT_MISMATCH')
                for group, event in zip(groups, events):
                    if (not isinstance(event, dict) or not is_address(event.get('payee'))
                            or event['payee'].lower() != group['payee']
                            or type(event.get('amount')) is not int
                            or event['amount'] != group['amount']):
                        raise PolicyRejected('CHAIN_RECEIPT_MISMATCH')
                batch_ids = [row['batch_id'] for row in conn.execute(
                    'SELECT batch_id FROM window_batches WHERE window_id = ? ORDER BY batch_id',
                    (window_id,))]
                for batch_id in batch_ids:
                    rows = conn.execute('SELECT intent_id FROM window_items WHERE batch_id = ? '
                                        'ORDER BY intent_id', (batch_id,)).fetchall()
                    for row in rows:
                        self._transition_payment(conn, row['intent_id'], 'Submitted',
                                                 f'Submitted:{tx_hash}', current_time)
                    conn.execute('UPDATE batches SET status = ?, tx_hash = ? WHERE batch_id = ?',
                                 ('Submitted', tx_hash, batch_id))
                conn.execute('UPDATE settlement_windows SET status = ?, tx_hash = ?, '
                             'chain_receipt_json = ? WHERE window_id = ?',
                             ('Submitted', tx_hash, receipt_json, window_id))
                conn.commit()
                return self.get_settlement_window(window_id)
            except Exception:
                conn.rollback()
                raise

    def mark_window_settled(self, window_id: str, tx_hash: str,
                            *, now: int | None = None) -> dict:
        current_time = int(time.time()) if now is None else now
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                window = conn.execute('SELECT * FROM settlement_windows WHERE window_id = ?',
                                      (window_id,)).fetchone()
                if window is None:
                    raise UnknownRecord(window_id)
                if tx_hash != window['tx_hash']:
                    raise InvalidStateTransition('Window transaction hash mismatch')
                if window['status'] == 'Settled':
                    conn.commit()
                    return self.get_settlement_window(window_id)
                if window['status'] != 'Submitted' or not window['chain_receipt_json']:
                    raise InvalidStateTransition('Window must have a verified submission receipt')
                batch_ids = [row['batch_id'] for row in conn.execute(
                    'SELECT batch_id FROM window_batches WHERE window_id = ? ORDER BY batch_id',
                    (window_id,))]
                for batch_id in batch_ids:
                    rows = conn.execute('SELECT intent_id FROM window_items WHERE batch_id = ? '
                                        'ORDER BY intent_id', (batch_id,)).fetchall()
                    for row in rows:
                        self._transition_payment(conn, row['intent_id'], 'Settled',
                                                 f'Settled:{tx_hash}', current_time)
                    conn.execute('UPDATE batches SET status = ? WHERE batch_id = ?',
                                 ('Settled', batch_id))
                conn.execute('UPDATE settlement_windows SET status = ? WHERE window_id = ?',
                             ('Settled', window_id))
                conn.commit()
                return self.get_settlement_window(window_id)
            except Exception:
                conn.rollback()
                raise

    def mark_batch_submitted(
        self, batch_id: str, tx_hash: str, *, now: int | None = None
    ) -> dict:
        """Record batch submission transaction hash and transition included payments to Submitted."""
        if not isinstance(tx_hash, str) or not tx_hash.strip():
            raise ValueError('tx_hash must be non-empty')
        tx_hash_clean = tx_hash.strip()
        current_time = int(time.time()) if now is None else now
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                batch = conn.execute(
                    'SELECT * FROM batches WHERE batch_id = ?', (batch_id,)
                ).fetchone()
                if batch is None:
                    raise UnknownRecord(batch_id)
                if conn.execute('SELECT 1 FROM window_batches WHERE batch_id = ?',
                                (batch_id,)).fetchone():
                    raise PolicyRejected('WINDOW_BATCH_REQUIRES_WINDOW_TRANSITION')
                if batch['status'] != 'Batched':
                    raise InvalidStateTransition(
                        f'Batch {batch_id} must be Batched, got {batch["status"]}'
                    )
                rows = conn.execute(
                    'SELECT intent_id FROM payments WHERE batch_id = ? '
                    'ORDER BY created_at ASC, intent_id ASC',
                    (batch_id,),
                ).fetchall()
                if not rows:
                    raise InvalidStateTransition(f'Batch {batch_id} has no payments')
                for row in rows:
                    self._transition_payment(
                        conn,
                        row['intent_id'],
                        'Submitted',
                        f'Submitted:{tx_hash_clean}',
                        current_time,
                    )
                conn.execute(
                    "UPDATE batches SET status = 'Submitted', tx_hash = ? WHERE batch_id = ?",
                    (tx_hash_clean, batch_id),
                )
                updated = conn.execute(
                    'SELECT * FROM batches WHERE batch_id = ?', (batch_id,)
                ).fetchone()
                conn.commit()
                return dict(updated)
            except Exception:
                conn.rollback()
                raise

    def mark_batch_settled(
        self, batch_id: str, tx_hash: str | None = None, *, now: int | None = None
    ) -> dict:
        """Confirm on-chain batch settlement and transition payments to Settled."""
        current_time = int(time.time()) if now is None else now
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                batch = conn.execute(
                    'SELECT * FROM batches WHERE batch_id = ?', (batch_id,)
                ).fetchone()
                if batch is None:
                    raise UnknownRecord(batch_id)
                if conn.execute('SELECT 1 FROM window_batches WHERE batch_id = ?',
                                (batch_id,)).fetchone():
                    raise PolicyRejected('WINDOW_BATCH_REQUIRES_WINDOW_TRANSITION')
                if batch['status'] != 'Submitted':
                    raise InvalidStateTransition(
                        f'Batch {batch_id} must be Submitted, got {batch["status"]}'
                    )
                recorded_hash = batch['tx_hash'] or ''
                if not recorded_hash:
                    raise InvalidStateTransition(f'Batch {batch_id} missing tx_hash')
                if tx_hash is not None and tx_hash.strip() != recorded_hash:
                    raise InvalidStateTransition(f'Batch {batch_id} tx_hash mismatch')
                rows = conn.execute(
                    'SELECT intent_id FROM payments WHERE batch_id = ? '
                    'ORDER BY created_at ASC, intent_id ASC',
                    (batch_id,),
                ).fetchall()
                if not rows:
                    raise InvalidStateTransition(f'Batch {batch_id} has no payments')
                for row in rows:
                    self._transition_payment(
                        conn,
                        row['intent_id'],
                        'Settled',
                        f'Settled:{recorded_hash}',
                        current_time,
                    )
                conn.execute(
                    "UPDATE batches SET status = 'Settled' WHERE batch_id = ?",
                    (batch_id,),
                )
                updated = conn.execute(
                    'SELECT * FROM batches WHERE batch_id = ?', (batch_id,)
                ).fetchone()
                conn.commit()
                return dict(updated)
            except Exception:
                conn.rollback()
                raise

    def get_payment(self, intent_id: str) -> dict:
        with self._connection() as conn:
            row = conn.execute(
                'SELECT * FROM payments WHERE intent_id = ?', (intent_id,)
            ).fetchone()
            if row is None:
                raise UnknownRecord(intent_id)
            return dict(row)

    def get_payment_evidence(self, intent_id: str) -> dict:
        with self._connection() as conn:
            row = conn.execute('SELECT * FROM payment_evidence WHERE intent_id = ?',
                               (intent_id,)).fetchone()
            if row is None:
                raise UnknownRecord(intent_id)
            return dict(row)

    def get_scheduler_snapshot(self, mandate_id: str) -> dict:
        """Read the session-wide payable queue and cap usage consistently."""
        with self._connection() as conn:
            conn.execute('BEGIN')
            mandate = conn.execute('SELECT * FROM mandates WHERE mandate_id = ?',
                                   (mandate_id,)).fetchone()
            if mandate is None:
                raise UnknownRecord(mandate_id)
            if mandate['endpoint_providers_json'] is None:
                raise PolicyRejected('V3_MANDATE_REQUIRED')
            outstanding = conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM payments WHERE mandate_id = ? "
                "AND state IN ('Reserved', 'DeliveryUncertain', 'Payable', 'Batched', 'Submitted')",
                (mandate_id,),
            ).fetchone()[0]
            rows = conn.execute(
                "SELECT intent_id, endpoint, payee, amount, payable_at FROM payments "
                "WHERE mandate_id = ? AND protocol_version = 'v3' AND state = 'Payable' "
                "ORDER BY payable_at, intent_id", (mandate_id,),
            ).fetchall()
            configs = json.loads(mandate['endpoint_providers_json'])
            if any(row['payable_at'] is None for row in rows):
                raise PolicyRejected('MISSING_PAYABLE_TIMESTAMP')
            queue = tuple(PayableItem(
                row['intent_id'], configs[row['endpoint']]['provider_id'],
                row['amount'], row['payable_at'], row['payee'],
            ) for row in rows)
            conn.commit()
            return {'mandate_id': mandate_id, 'admission_cap': mandate['admission_cap'],
                    'outstanding_amount': outstanding, 'queue': queue}

    def log_scheduler_decision(self, mandate_id: str, decision: LSMDecision,
                               *, window_id: str | None = None) -> dict:
        """Persist an audit record after any selected window is created."""
        if (decision.submit != bool(decision.selected_ids)
                or (decision.submit and
                    decision.actual_count > decision.snapshot['candidate_count'])
                or (not decision.submit and window_id is not None)):
            raise ValueError('Inconsistent scheduler decision')
        with self._connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            try:
                if not conn.execute('SELECT 1 FROM mandates WHERE mandate_id = ?',
                                    (mandate_id,)).fetchone():
                    raise UnknownRecord(mandate_id)
                if decision.submit:
                    if window_id is None:
                        raise ValueError('A submitted decision requires a window')
                    row = conn.execute('SELECT mandate_id FROM settlement_windows WHERE window_id = ?',
                                       (window_id,)).fetchone()
                    ids = {item['intent_id'] for item in conn.execute(
                        'SELECT intent_id FROM window_items WHERE window_id = ?', (window_id,))}
                    if row is None or row['mandate_id'] != mandate_id or ids != set(decision.selected_ids):
                        raise PolicyRejected('DECISION_WINDOW_MISMATCH')
                cursor = conn.execute(
                    'INSERT INTO scheduler_decisions '
                    '(mandate_id, decided_at, snapshot_json, submit, reason, target_count, '
                    'actual_count, selected_ids_json, window_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                    (mandate_id, decision.snapshot['now'],
                     json.dumps(decision.snapshot, sort_keys=True, separators=(',', ':')),
                     int(decision.submit), decision.reason, decision.target_count,
                     decision.actual_count, json.dumps(decision.selected_ids), window_id),
                )
                conn.commit()
                return self.get_scheduler_decision(cursor.lastrowid)
            except Exception:
                conn.rollback()
                raise

    def get_scheduler_decision(self, decision_id: int) -> dict:
        with self._connection() as conn:
            row = conn.execute('SELECT * FROM scheduler_decisions WHERE decision_id = ?',
                               (decision_id,)).fetchone()
            if row is None:
                raise UnknownRecord(str(decision_id))
            result = dict(row)
            result['snapshot'] = json.loads(result.pop('snapshot_json'))
            result['selected_ids'] = json.loads(result.pop('selected_ids_json'))
            result['submit'] = bool(result['submit'])
            return result

    def get_scheduler_decisions(self, mandate_id: str) -> list[dict]:
        with self._connection() as conn:
            ids = [row['decision_id'] for row in conn.execute(
                'SELECT decision_id FROM scheduler_decisions WHERE mandate_id = ? '
                'ORDER BY decision_id', (mandate_id,))]
        return [self.get_scheduler_decision(decision_id) for decision_id in ids]

    def get_batch(self, batch_id: str) -> dict:
        with self._connection() as conn:
            row = conn.execute(
                'SELECT * FROM batches WHERE batch_id = ?', (batch_id,)
            ).fetchone()
            if row is None:
                raise UnknownRecord(batch_id)
            return dict(row)

    def get_payment_events(self, intent_id: str) -> list[dict]:
        with self._connection() as conn:
            if not conn.execute('SELECT 1 FROM payments WHERE intent_id = ?', (intent_id,)).fetchone():
                raise UnknownRecord(intent_id)
            rows = conn.execute(
                'SELECT * FROM settlement_events WHERE intent_id = ? ORDER BY event_id ASC',
                (intent_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_mandate_summary(self, mandate_id: str) -> dict:
        with self._connection() as conn:
            mandate = conn.execute(
                'SELECT * FROM mandates WHERE mandate_id = ?', (mandate_id,)
            ).fetchone()
            if mandate is None:
                raise UnknownRecord(mandate_id)
            state_rows = conn.execute(
                'SELECT state, COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS amt '
                'FROM payments WHERE mandate_id = ? GROUP BY state',
                (mandate_id,),
            ).fetchall()
            state_counts = {row['state']: int(row['cnt']) for row in state_rows}
            state_amounts = {row['state']: int(row['amt']) for row in state_rows}
            used_budget = sum(
                amt for state, amt in state_amounts.items() if state != 'Cancelled'
            )
            settled_amount = state_amounts.get('Settled', 0)
            session_cap = int(mandate['session_cap'])
            admission_cap = int(mandate['admission_cap'])
            outstanding_amount = sum(
                amount for state, amount in state_amounts.items()
                if state in {'Reserved', 'DeliveryUncertain', 'Payable', 'Batched', 'Submitted'}
            )
            payee_rows = conn.execute(
                "SELECT payee, COALESCE(SUM(amount), 0) AS total "
                "FROM payments WHERE mandate_id = ? AND state = 'Settled' GROUP BY payee",
                (mandate_id,),
            ).fetchall()
            payee_settled_amounts = {row['payee']: int(row['total']) for row in payee_rows}
            return {
                'mandate_id': mandate_id,
                'session_cap': session_cap,
                'admission_cap': admission_cap,
                'used_budget': used_budget,
                'remaining_budget': session_cap - used_budget,
                'outstanding_amount': outstanding_amount,
                'outstanding_capacity': admission_cap - outstanding_amount,
                'settled_amount': settled_amount,
                'state_counts': state_counts,
                'state_amounts': state_amounts,
                'payee_settled_amounts': payee_settled_amounts,
            }
