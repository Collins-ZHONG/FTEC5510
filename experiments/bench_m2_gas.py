"""Local EVM Gas comparison for identical individual, gross and net workloads."""

import hashlib
import json
from pathlib import Path
from xml.sax.saxutils import escape

from eth_account import Account
from web3 import Web3
from web3.logs import DISCARD

from contracts.evm_client import OPTIMIZER_RUNS, SOLC_VERSION, compile_contract, deploy_ledger, transact


def receipt_data(receipt) -> dict:
    return {"transaction_hash": Web3.to_hex(receipt.transactionHash),
            "block_number": receipt.blockNumber, "status": receipt.status,
            "gas_used": receipt.gasUsed, "receipt": json.loads(Web3.to_json(receipt))}


def workload(size: int, payee_count: int) -> list[dict]:
    if size <= 0 or payee_count <= 0 or payee_count > size:
        raise ValueError('Invalid workload dimensions')
    payees = [Account.from_key(Web3.keccak(text=f'ftec5510-m2-gas-payee-{index}')).address
              for index in range(payee_count)]
    return [{"intent_id": f"purchase-{index:03d}", "payee": payees[index % payee_count],
             "amount": 2 if index % 10 < 7 else 15}
            for index in range(size)]


def run_mode(compiled: dict, purchases: list[dict], mode: str) -> dict:
    web3, contract, deployment = deploy_ledger(compiled)
    admin, owner, gateway = web3.eth.accounts[:3]
    total = sum(item['amount'] for item in purchases)
    session_id = Web3.keccak(text='m2-gas-session')
    credit = transact(web3, contract.functions.credit(owner, total), admin)
    creation = transact(web3, contract.functions.createSession(session_id, gateway, total), owner)
    if mode == 'individual':
        chunks = [[item] for item in purchases]
    elif mode == 'gross_batch':
        chunks = [purchases]
    elif mode == 'payee_aggregated':
        totals: dict[str, int] = {}
        for item in purchases:
            totals[item['payee']] = totals.get(item['payee'], 0) + item['amount']
        chunks = [[{"payee": payee, "amount": amount} for payee, amount in
                   sorted(totals.items(), key=lambda pair: pair[0].lower())]]
    else:
        raise ValueError(f'Unknown mode: {mode}')
    settlements = []
    event_total = 0
    for index, chunk in enumerate(chunks):
        batch_id = Web3.keccak(text=f'm2-gas-batch-{index}')
        receipt = transact(web3, contract.functions.settleBatch(
            session_id, batch_id, [item['payee'] for item in chunk],
            [item['amount'] for item in chunk]), gateway)
        payment_events = contract.events.PaymentSettled().process_receipt(receipt, errors=DISCARD)
        batch_events = contract.events.BatchSettled().process_receipt(receipt, errors=DISCARD)
        assert len(payment_events) == len(chunk) and len(batch_events) == 1
        event_total += sum(event['args']['amount'] for event in payment_events)
        settlements.append({**receipt_data(receipt),
                            'batch_id': Web3.to_hex(batch_id),
                            'payees': [item['payee'] for item in chunk],
                            'amounts': [item['amount'] for item in chunk],
                            'event_amounts': [event['args']['amount'] for event in payment_events]})
    expected: dict[str, int] = {}
    for item in purchases:
        expected[item['payee']] = expected.get(item['payee'], 0) + item['amount']
    actual = {payee: contract.functions.balances(payee).call() for payee in expected}
    assert all(receipt['status'] == 1 for receipt in settlements)
    assert contract.functions.balances(owner).call() == 0
    assert contract.functions.sessions(session_id).call()[3] == total
    assert actual == expected and event_total == total
    gas = sum(receipt['gas_used'] for receipt in settlements)
    return {
        'mode': mode, 'purchase_count': len(purchases), 'payee_count': len(expected),
        'settlement_transactions': len(settlements), 'settlement_gas_total': gas,
        'gas_per_purchase': gas / len(purchases),
        'initialization_gas': {'deployment': deployment.gasUsed,
                               'credit': credit.gasUsed, 'session_creation': creation.gasUsed},
        'initialization_receipts': {'deployment': receipt_data(deployment),
                                    'credit': receipt_data(credit),
                                    'session_creation': receipt_data(creation)},
        'settlement_receipts': settlements,
        'final_balances': {'owner': 0, 'payees': actual},
        'event_amount_total': event_total,
    }


def render_chart(cases: list[dict], path: Path) -> None:
    width, label_width, bar_width, row_height = 1080, 180, 730, 76
    height = 105 + row_height * len(cases)
    maximum = max(mode['settlement_gas_total'] for case in cases
                  for mode in case['modes'].values())
    colors = {'individual': '#b44c43', 'gross_batch': '#377c82',
              'payee_aggregated': '#4a6840'}
    labels = {'individual': 'Individual', 'gross_batch': 'Gross batch',
              'payee_aggregated': 'Payee aggregated'}
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
             f'viewBox="0 0 {width} {height}">',
             '<rect width="100%" height="100%" fill="white"/>',
             '<text x="24" y="32" font-family="Arial" font-size="19" fill="#202725">'
             'M2 settlement Gas by workload</text>',
             '<text x="24" y="54" font-family="Arial" font-size="12" fill="#4d5552">'
             'Local Py-EVM, successful settlement transactions only</text>']
    for index, mode in enumerate(colors):
        x = 550 + index * 170
        parts.append(f'<rect x="{x}" y="25" width="12" height="12" fill="{colors[mode]}"/>')
        parts.append(f'<text x="{x + 18}" y="35" font-family="Arial" font-size="12">'
                     f'{escape(labels[mode])}</text>')
    for row, case in enumerate(cases):
        top = 78 + row * row_height
        parts.append(f'<text x="24" y="{top + 31}" font-family="Arial" font-size="13" '
                     f'fill="#202725">N={case["size"]}, payees={case["payee_count"]}</text>')
        for index, mode in enumerate(colors):
            gas = case['modes'][mode]['settlement_gas_total']
            y = top + index * 20
            length = round(gas / maximum * bar_width)
            parts.append(f'<rect x="{label_width}" y="{y}" width="{length}" height="13" '
                         f'fill="{colors[mode]}"/>')
            parts.append(f'<text x="{label_width + length + 7}" y="{y + 11}" '
                         f'font-family="Arial" font-size="11" fill="#202725">{gas:,}</text>')
    parts.append('</svg>')
    path.write_text(''.join(parts), encoding='utf-8')


def run_benchmark(*, sizes: tuple[int, ...] = (1, 5, 10, 50),
                  payee_counts: tuple[int, ...] = (1, 2, 5, 10),
                  output_dir: Path = Path('outputs/v3_m2/gas')) -> dict:
    compiled = compile_contract()
    cases = []
    for size in sizes:
        for count in payee_counts:
            if count > size:
                continue
            purchases = workload(size, count)
            modes = {mode: run_mode(compiled, purchases, mode)
                     for mode in ('individual', 'gross_batch', 'payee_aggregated')}
            individual = modes['individual']['settlement_gas_total']
            gross = modes['gross_batch']['settlement_gas_total']
            net = modes['payee_aggregated']['settlement_gas_total']
            cases.append({
                'size': size, 'payee_count': count, 'purchases': purchases,
                'workload_total': sum(item['amount'] for item in purchases),
                'modes': modes,
                'savings_vs_individual_percent': (individual - net) / individual * 100,
                'savings_vs_gross_percent': (gross - net) / gross * 100,
            })
    source = Path(__file__).resolve().parents[1] / 'contracts' / 'SettlementLedger.sol'
    result = {
        'backend': 'EthereumTesterProvider/Py-EVM',
        'solidity_version': SOLC_VERSION,
        'optimizer': {'enabled': True, 'runs': OPTIMIZER_RUNS},
        'contract_source_sha256': hashlib.sha256(source.read_bytes()).hexdigest(),
        'method': 'Fresh chain per mode; same complete ordered purchases and initial state. '
                  'Successful settlement Gas only; initialization reported separately.',
        'sizes': list(sizes), 'payee_counts': list(payee_counts), 'cases': cases,
    }
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / 'gas_comparison.json').write_text(json.dumps(result, indent=2), encoding='utf-8')
    render_chart(cases, output_dir / 'gas_comparison.svg')
    return result


if __name__ == '__main__':
    result = run_benchmark()
    for case in result['cases']:
        print(f"N={case['size']}, payees={case['payee_count']}: "
              f"individual={case['modes']['individual']['settlement_gas_total']}, "
              f"gross={case['modes']['gross_batch']['settlement_gas_total']}, "
              f"net={case['modes']['payee_aggregated']['settlement_gas_total']}")
    print('Raw receipts and chart: outputs/v3_m2/gas/')
