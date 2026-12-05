"""Run fixed M4 fault injections and preserve machine-readable evidence."""

import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
CASES = {
    'F-01': 'timeout_after_provider_execution',
    'F-02': 'http_500_keeps_unknown_amount_reserved',
    'F-03': 'forged_receipt_does_not_advance_payment',
    'F-04': 'restart_after_provider_and_chain_execution',
    'F-05': 'gas_and_owner_balance_shortage',
    'F-06': 'duplicate_recovery_and_changed_window_id_limit',
}
REGRESSIONS = {
    'reserved-crash': 'reserved_after_gateway_crash_recovers_from_persisted_provider_status',
    'reserved-unknown': 'reserved_with_acceptance_keeps_budget_if_provider_has_no_status_or_errors',
    'not-dispatched': 'reserved_without_acceptance_is_not_delivery_recovery_candidate',
}


def run_m4_check(output_dir: Path = ROOT / 'outputs' / 'v3_m4') -> dict:
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env['M4_EVIDENCE_DIR'] = str(output_dir / 'cases')
    command = [sys.executable, '-m', 'pytest', '-v',
               'tests/test_m4_recovery.py',
               f'--junitxml={output_dir / "faults.xml"}']
    process = subprocess.run(command, cwd=ROOT, env=env, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             check=False)
    (output_dir / 'test_run.log').write_text(process.stdout, encoding='utf-8')
    suite = ET.parse(output_dir / 'faults.xml').getroot()
    testcases = {case.attrib['name']: case for case in suite.iter('testcase')}
    rows = []
    for case_id, name in CASES.items():
        test = testcases.get(f'test_{case_id.lower().replace("-", "")}_{name}')
        evidence_path = output_dir / 'cases' / f'{case_id}.json'
        passed = (test is not None and test.find('failure') is None
                  and test.find('error') is None and evidence_path.exists())
        evidence = json.loads(evidence_path.read_text(encoding='utf-8')) if passed else None
        rows.append({'case': case_id, 'injection': name, 'passed': passed,
                     'accounting': evidence['accounting'] if evidence else None,
                     'evidence_file': f'cases/{case_id}.json' if passed else None})
    regressions = []
    for label, name in REGRESSIONS.items():
        test = testcases.get(f'test_{name}')
        evidence_path = output_dir / 'cases' / f'{label}.json'
        passed = (test is not None and test.find('failure') is None
                  and test.find('error') is None
                  and (label == 'not-dispatched' or evidence_path.exists()))
        regressions.append({'case': label, 'passed': passed,
                            'evidence_file': f'cases/{label}.json'
                            if evidence_path.exists() else None})
    summary = {
        'backend': 'EthereumTesterProvider/Py-EVM (chain kept in process across object restart)',
        'test_exit_code': process.returncode,
        'six_cases_passed': all(row['passed'] for row in rows),
        'cases': rows,
        'reserved_crash_regressions_passed': all(row['passed'] for row in regressions),
        'reserved_crash_regressions': regressions,
        'junit_file': 'faults.xml', 'log_file': 'test_run.log',
    }
    (output_dir / 'summary.json').write_text(json.dumps(summary, indent=2),
                                              encoding='utf-8')
    if (process.returncode or not summary['six_cases_passed']
            or not summary['reserved_crash_regressions_passed']):
        raise RuntimeError(f'M4 check failed; see {output_dir / "test_run.log"}')
    return summary


if __name__ == '__main__':
    result = run_m4_check()
    print(f"M4: {sum(case['passed'] for case in result['cases'])}/6 fault cases passed")
