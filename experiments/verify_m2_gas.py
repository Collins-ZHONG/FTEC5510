"""Recalculate M2 Gas results from saved local-EVM transaction receipts."""

import json
from pathlib import Path


def verify_gas_file(path: Path = Path('outputs/v3_m2/gas/gas_comparison.json')) -> list[dict]:
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    verified = []
    for case in data['cases']:
        totals = {}
        initialization = None
        for name in ('individual', 'gross_batch', 'payee_aggregated'):
            mode = case['modes'][name]
            receipts = mode['settlement_receipts']
            assert receipts and all(receipt['status'] == receipt['receipt']['status'] == 1
                                    for receipt in receipts)
            assert all(receipt['gas_used'] == receipt['receipt']['gasUsed']
                       for receipt in receipts)
            gas = sum(receipt['receipt']['gasUsed'] for receipt in receipts)
            amount = sum(sum(receipt['amounts']) for receipt in receipts)
            assert gas == mode['settlement_gas_total']
            assert gas / case['size'] == mode['gas_per_purchase']
            assert amount == mode['event_amount_total'] == case['workload_total']
            assert len(receipts) == mode['settlement_transactions']
            if initialization is None:
                initialization = mode['initialization_gas']
            else:
                assert initialization == mode['initialization_gas']
            totals[name] = gas
        assert len(case['purchases']) == case['size']
        assert sum(item['amount'] for item in case['purchases']) == case['workload_total']
        individual, gross, net = (totals[name] for name in
                                  ('individual', 'gross_batch', 'payee_aggregated'))
        assert abs((individual - net) / individual * 100
                   - case['savings_vs_individual_percent']) < 1e-9
        assert abs((gross - net) / gross * 100
                   - case['savings_vs_gross_percent']) < 1e-9
        verified.append({'size': case['size'], 'payee_count': case['payee_count'],
                         'individual_gas': individual, 'gross_gas': gross, 'net_gas': net})
    return verified


if __name__ == '__main__':
    rows = verify_gas_file()
    print(f'{len(rows)} M2 Gas cases verified from saved receipts')
