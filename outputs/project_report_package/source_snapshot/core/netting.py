"""Deterministic payee aggregation for verified v3 payable entries."""

from dataclasses import dataclass
import re
from collections import defaultdict
from collections.abc import Sequence

from eth_utils import is_address, to_checksum_address

from core.crypto import digest_json


DIGEST_VERSION = "v3-payee-netting-1"
_HASH = re.compile(r"0x[0-9a-f]{64}\Z")


@dataclass(frozen=True)
class PayableEntry:
    intent_id: str
    mandate_id: str
    provider_id: str
    payee: str
    amount: int
    receipt_hash: str
    state: str = "Payable"
    protocol_version: str = "v3"
    receipt_status: str = "DELIVERED"
    verified_receipt: bool = False


@dataclass(frozen=True)
class NettingResult:
    window_id: str
    mandate_id: str
    items: tuple[dict, ...]
    groups: tuple[dict, ...]
    total_amount: int
    records_digest: str


def net_payable_entries(window_id: str, mandate_id: str,
                        entries: Sequence[PayableEntry]) -> NettingResult:
    """Aggregate a trusted ledger snapshot; input order does not affect output."""
    if not window_id or not mandate_id or not entries:
        raise ValueError("window_id, mandate_id and entries are required")
    seen: set[str] = set()
    items: list[dict] = []
    for entry in entries:
        if (not isinstance(entry, PayableEntry) or not entry.intent_id
                or entry.intent_id in seen or entry.mandate_id != mandate_id
                or not entry.provider_id or not is_address(entry.payee)
                or type(entry.amount) is not int or entry.amount <= 0
                or not isinstance(entry.receipt_hash, str)
                or not _HASH.fullmatch(entry.receipt_hash)
                or entry.state != "Payable" or entry.protocol_version != "v3"
                or entry.receipt_status != "DELIVERED" or entry.verified_receipt is not True):
            raise ValueError("Invalid, duplicate or unverified payable entry")
        seen.add(entry.intent_id)
        items.append({
            "intent_id": entry.intent_id, "provider_id": entry.provider_id,
            "payee": entry.payee.lower(), "amount": entry.amount,
            "receipt_hash": entry.receipt_hash,
        })
    items.sort(key=lambda item: item["intent_id"])
    totals: dict[str, int] = defaultdict(int)
    for item in items:
        totals[item["payee"]] += item["amount"]
    groups = tuple({"payee": payee, "chain_payee": to_checksum_address(payee),
                    "amount": totals[payee], "event_index": index}
                   for index, payee in enumerate(sorted(totals)))
    total = sum(item["amount"] for item in items)
    if total != sum(group["amount"] for group in groups):
        raise ValueError("Aggregation does not conserve amount")
    digest = digest_json({"version": DIGEST_VERSION, "window_id": window_id,
                          "mandate_id": mandate_id, "items": items})
    return NettingResult(window_id, mandate_id, tuple(items), groups, total, digest)
