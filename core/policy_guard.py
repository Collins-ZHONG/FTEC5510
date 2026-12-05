"""Stateless signature and policy checks; budget reservation is a separate step."""

from collections.abc import Mapping, Set
from dataclasses import dataclass
from enum import Enum

from eth_utils import is_address, is_same_address

from core.crypto import digest_json, verify_record
from core.models import (
    AuthorizationMandate,
    GatewayAcceptance,
    PaymentIntent,
    ServiceQuote,
    ServiceReceipt,
)


class DecisionCode(str, Enum):
    ALLOWED = "ALLOWED"
    INVALID_OWNER = "INVALID_OWNER"
    INVALID_AUTHORIZATION_SIGNATURE = "INVALID_AUTHORIZATION_SIGNATURE"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"
    MANDATE_MISMATCH = "MANDATE_MISMATCH"
    INVALID_INTENT_SIGNATURE = "INVALID_INTENT_SIGNATURE"
    ENDPOINT_NOT_ALLOWED = "ENDPOINT_NOT_ALLOWED"
    PAYEE_NOT_ALLOWED = "PAYEE_NOT_ALLOWED"
    PRICE_LIMIT = "PRICE_LIMIT"


@dataclass(frozen=True)
class PolicyDecision:
    code: DecisionCode

    @property
    def allowed(self) -> bool:
        return self.code == DecisionCode.ALLOWED


def check_payment(
    mandate: AuthorizationMandate,
    intent: PaymentIntent,
    *,
    trusted_owner: str,
    endpoint_payees: Mapping[str, str],
    revoked_mandate_ids: Set[str],
    now: int,
) -> PolicyDecision:
    """Check one request against trusted gateway state, without reserving funds."""
    if not is_address(trusted_owner) or not is_same_address(mandate.owner, trusted_owner):
        return PolicyDecision(DecisionCode.INVALID_OWNER)
    if not verify_record(mandate, trusted_owner):
        return PolicyDecision(DecisionCode.INVALID_AUTHORIZATION_SIGNATURE)
    if now >= mandate.expires_at:
        return PolicyDecision(DecisionCode.EXPIRED)
    if mandate.mandate_id in revoked_mandate_ids:
        return PolicyDecision(DecisionCode.REVOKED)
    if intent.mandate_id != mandate.mandate_id:
        return PolicyDecision(DecisionCode.MANDATE_MISMATCH)
    if not verify_record(intent, mandate.agent):
        return PolicyDecision(DecisionCode.INVALID_INTENT_SIGNATURE)
    if intent.endpoint not in mandate.allowed_endpoints:
        return PolicyDecision(DecisionCode.ENDPOINT_NOT_ALLOWED)
    payee = endpoint_payees.get(intent.endpoint)
    if not payee or not is_address(payee) or not is_same_address(intent.payee, payee):
        return PolicyDecision(DecisionCode.PAYEE_NOT_ALLOWED)
    if intent.amount > mandate.max_per_tx:
        return PolicyDecision(DecisionCode.PRICE_LIMIT)
    return PolicyDecision(DecisionCode.ALLOWED)


def verify_quote_binding(
    quote: ServiceQuote,
    intent: PaymentIntent,
    *,
    trusted_payee: str,
    now: int,
    trusted_provider: str | None = None,
    provider_id: str | None = None,
) -> bool:
    """Verify provider signature, expiry, and every quote field bound to the intent."""
    return (
        is_address(trusted_payee)
        and (provider_id is None or quote.provider_id == provider_id)
        and now < quote.expires_at
        and intent.quote_id == quote.quote_id
        and intent.endpoint == quote.endpoint
        and intent.amount == quote.amount
        and intent.param_hash == quote.param_hash
        and is_same_address(intent.payee, quote.payee)
        and is_same_address(quote.payee, trusted_payee)
        and verify_record(quote, trusted_payee if trusted_provider is None else trusted_provider)
    )


def verify_acceptance_binding(
    acceptance: GatewayAcceptance,
    intent: PaymentIntent,
    quote: ServiceQuote,
    *,
    provider_id: str,
    trusted_gateway: str,
) -> bool:
    return (
        is_address(trusted_gateway)
        and acceptance.intent_id == intent.intent_id
        and acceptance.mandate_id == intent.mandate_id
        and acceptance.provider_id == provider_id
        and acceptance.reserved_amount == intent.amount
        and acceptance.intent_digest == digest_json(intent.model_dump(mode="json"))
        and acceptance.quote_digest == digest_json(quote.model_dump(mode="json"))
        and verify_record(acceptance, trusted_gateway)
    )


def verify_service_receipt(
    receipt: ServiceReceipt,
    acceptance: GatewayAcceptance,
    *,
    trusted_provider: str,
) -> bool:
    if not is_address(trusted_provider):
        return False
    if (receipt.intent_id != acceptance.intent_id
            or receipt.provider_id != acceptance.provider_id
            or receipt.intent_digest != acceptance.intent_digest
            or receipt.quote_digest != acceptance.quote_digest
            or not verify_record(receipt, trusted_provider)):
        return False
    if receipt.delivery_status == "DELIVERED":
        return receipt.charged_amount == acceptance.reserved_amount
    return receipt.charged_amount == 0
