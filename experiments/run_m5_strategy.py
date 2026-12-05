"""Execute paired M5 workloads, seed-level rows, CIs and reproducible figures."""

import argparse
import csv
from datetime import datetime, timezone
import gzip
import json
import math
from pathlib import Path
import platform
import sys

from experiments.m5_strategy import (
    EVALUATION_SEEDS,
    POLICY_LABELS,
    POLICY_NAMES,
    PURCHASES_PER_TRACE,
    RESULT_METRICS,
    M2GasCostModel,
    build_scenarios,
    experiment_configuration,
    generate_trace,
    simulate,
)
from experiments.plot_strategy_results import rebuild_from_csv


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT = ROOT / 'outputs'
GAS_FILE = ROOT / 'outputs' / 'v3_m2' / 'gas' / 'gas_comparison.json'
T_CRITICAL_DF29 = 2.045229642
METRIC_LABELS = {
    'settlement_transaction_count': 'Settlement transaction count',
    'simulated_gas_total': 'Simulated settlement Gas total',
    'simulated_gas_per_purchase': 'Simulated Gas per purchase',
    'simulated_fee_index': 'Simulated fee index (Gas × multiplier)',
    'p50_settlement_wait_seconds': 'P50 settlement wait',
    'p95_settlement_wait_seconds': 'P95 settlement wait',
    'peak_outstanding_amount': 'Peak outstanding amount',
    'completed_rate': 'Completed rate',
    'delayed_rate': 'Delayed among completed rate',
    'rejected_rate': 'Rejected rate',
    'reconciliation_difference': 'Reconciliation difference',
}
METRIC_UNITS = {
    'settlement_transaction_count': 'transactions',
    'simulated_gas_total': 'simulated Gas units',
    'simulated_gas_per_purchase': 'simulated Gas units / request',
    'simulated_fee_index': 'simulated weighted Gas units',
    'p50_settlement_wait_seconds': 'seconds',
    'p95_settlement_wait_seconds': 'seconds',
    'peak_outstanding_amount': 'minor units',
    'completed_rate': 'percent', 'delayed_rate': 'percent',
    'rejected_rate': 'percent', 'reconciliation_difference': 'minor units',
}
CSV_FIELDS = [
    'scenario', 'regime', 'fee_condition', 'cap_condition', 'seed', 'policy',
    'policy_label', 'trace_sha256', 'request_count', 'settlement_transaction_count',
    'simulated_gas_total', 'simulated_gas_per_purchase', 'simulated_fee_index',
    'p50_settlement_wait_seconds', 'p95_settlement_wait_seconds',
    'peak_outstanding_amount', 'admission_cap', 'completed_count', 'completed_rate',
    'delayed_completed_count', 'delayed_rate', 'rejected_count', 'rejected_rate',
    'settled_amount', 'session_cap', 'reconciliation_difference',
    'duplicate_settlement_count', 'missing_settlement_count', 'terminal_request_count',
]


def _mean_interval(values: list[float]) -> dict:
    mean = sum(values) / len(values)
    if len(values) < 2:
        return {'mean': mean, 'ci95_low': mean, 'ci95_high': mean,
                'standard_error': 0.0, 'n': len(values)}
    variance = sum((value - mean) ** 2 for value in values) / (len(values) - 1)
    standard_error = math.sqrt(variance / len(values))
    margin = T_CRITICAL_DF29 * standard_error
    return {'mean': mean, 'ci95_low': mean - margin, 'ci95_high': mean + margin,
            'standard_error': standard_error, 'n': len(values)}


def summarize(rows: list[dict]) -> dict:
    by_scenario: dict[str, dict[str, dict[int, dict]]] = {}
    for row in rows:
        by_scenario.setdefault(row['scenario'], {}).setdefault(row['policy'], {})[
            row['seed']] = row
    scenarios = {}
    for scenario, policies in by_scenario.items():
        scenario_summary = {'policies': {}}
        reference = policies['lsm_adaptive']
        for policy in POLICY_NAMES:
            runs = policies[policy]
            metrics = {}
            differences = {}
            for metric in RESULT_METRICS:
                values = [float(run[metric]) for _, run in sorted(runs.items())]
                paired = [float(runs[seed][metric]) - float(reference[seed][metric])
                          for seed in sorted(runs)]
                metrics[metric] = _mean_interval(values)
                differences[metric] = _mean_interval(paired)
            scenario_summary['policies'][policy] = {
                'label': POLICY_LABELS[policy], 'seed_count': len(runs),
                'metrics': metrics,
                'paired_difference_vs_lsm_adaptive': differences,
            }
        scenarios[scenario] = scenario_summary
    return {
        'experiment': 'M5 paired strategy evaluation',
        'confidence_level': 0.95,
        'paired_reference_policy': 'lsm_adaptive',
        'paired_difference_sign': 'strategy metric minus LSM-Adaptive metric; negative is lower',
        'interval_method': 'two-sided Student t interval, df=29, critical value=2.045229642',
        'metric_labels': METRIC_LABELS, 'metric_units': METRIC_UNITS,
        'scenarios': scenarios,
    }


def _write_csv(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('w', newline='', encoding='utf-8') as stream:
        writer = csv.DictWriter(stream, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)


def _save_trace(path: Path, trace: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(trace, sort_keys=True, separators=(',', ':'),
                         ensure_ascii=True, allow_nan=False).encode('utf-8')
    path.write_bytes(gzip.compress(payload, mtime=0))


def run_experiment(*, output_dir: str | Path = DEFAULT_OUTPUT,
                   gas_file: str | Path = GAS_FILE,
                   seeds: tuple[int, ...] = EVALUATION_SEEDS,
                   purchases_per_trace: int = PURCHASES_PER_TRACE,
                   regimes: tuple[str, ...] = ('steady', 'sparse', 'bursty')) -> dict:
    output_dir = Path(output_dir).resolve()
    gas_model = M2GasCostModel(gas_file)
    config = experiment_configuration(gas_model)
    config['runtime_override'] = {
        'seeds': list(seeds), 'purchases_per_trace': purchases_per_trace,
        'regimes': list(regimes),
        'is_full_evaluation': (tuple(seeds) == EVALUATION_SEEDS
                               and purchases_per_trace == PURCHASES_PER_TRACE
                               and set(regimes) == {'steady', 'sparse', 'bursty'}),
    }
    config['runtime'] = {
        'python': sys.version,
        'platform': platform.platform(),
        'started_at_utc': datetime.now(timezone.utc).isoformat(),
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    trace_dir = output_dir / 'strategy_traces'
    config_path = output_dir / 'strategy_config.json'
    config_path.write_text(json.dumps(config, indent=2), encoding='utf-8')

    rows = []
    trace_manifest = []
    scenarios = [scenario for scenario in build_scenarios()
                 if scenario.regime in regimes]
    for regime in regimes:
        for seed in seeds:
            trace = generate_trace(regime, seed, count=purchases_per_trace)
            trace_path = trace_dir / f'{regime}_seed_{seed:02d}.json.gz'
            _save_trace(trace_path, trace)
            trace_manifest.append({
                'regime': regime, 'seed': seed,
                'trace_sha256': trace['trace_sha256'],
                'file': trace_path.relative_to(output_dir).as_posix(),
                'request_count': len(trace['requests']),
                'arrival_horizon_seconds': trace['arrival_horizon_seconds'],
            })
            for scenario in (item for item in scenarios if item.regime == regime):
                for policy in POLICY_NAMES:
                    result = simulate(trace, scenario, policy, gas_model)
                    rows.append(result)

    _write_csv(output_dir / 'strategy_runs.csv', rows)
    summary_path = output_dir / 'strategy_summary.json'
    summary, figures = rebuild_from_csv(
        output_dir / 'strategy_runs.csv', summary_path, output_dir / 'figures')

    expected_runs = len(regimes) * len(seeds) * 3 * len(POLICY_NAMES)
    pair_hashes_valid = all(
        len({row['trace_sha256'] for row in rows
             if row['scenario'] == scenario.name and row['seed'] == seed}) == 1
        for scenario in scenarios for seed in seeds)
    acceptance = {
        'experiment': 'M5 paired strategy evaluation',
        'is_full_evaluation': config['runtime_override']['is_full_evaluation'],
        'rows_written': len(rows), 'expected_rows': expected_runs,
        'trace_files_written': len(trace_manifest),
        'scenario_count': len(scenarios), 'policy_count': len(POLICY_NAMES),
        'seeds_per_regime': len(seeds), 'purchases_per_trace': purchases_per_trace,
        'paired_trace_hashes_match': pair_hashes_valid,
        'all_reconciliation_differences_zero': all(
            row['reconciliation_difference'] == 0 for row in rows),
        'no_duplicate_or_missing_settlements': all(
            row['duplicate_settlement_count'] == 0
            and row['missing_settlement_count'] == 0 for row in rows),
        'all_runs_terminal': all(row['terminal_request_count'] == row['request_count']
                                 for row in rows),
        'all_caps_respected': all(row['peak_outstanding_amount'] <= row['admission_cap']
                                  for row in rows),
        'figure_count': len(figures),
        'figures': [path.relative_to(output_dir).as_posix() for path in figures],
        'trace_manifest': trace_manifest,
        'files': {
            'raw_runs': 'strategy_runs.csv', 'summary': 'strategy_summary.json',
            'config': 'strategy_config.json',
            'trace_directory': 'strategy_traces/', 'figure_directory': 'figures/',
        },
        'finished_at_utc': datetime.now(timezone.utc).isoformat(),
    }
    acceptance_path = output_dir / 'strategy_manifest.json'
    acceptance_path.write_text(json.dumps(acceptance, indent=2), encoding='utf-8')
    if (len(rows) != expected_runs or not pair_hashes_valid
            or not acceptance['all_reconciliation_differences_zero']
            or not acceptance['no_duplicate_or_missing_settlements']
            or not acceptance['all_runs_terminal'] or not acceptance['all_caps_respected']
            or len(figures) < 6):
        raise RuntimeError(f'M5 acceptance failed; see {acceptance_path}')
    return acceptance


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output-dir', type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument('--gas-file', type=Path, default=GAS_FILE)
    parser.add_argument('--smoke', action='store_true',
                        help='run a small mechanics check, not the full evaluation')
    arguments = parser.parse_args()
    if arguments.smoke:
        result = run_experiment(output_dir=arguments.output_dir / 'v3_m5_smoke',
                                gas_file=arguments.gas_file, seeds=(1,),
                                purchases_per_trace=80, regimes=('steady',))
        print(f"M5 smoke check: {result['rows_written']} runs; full evaluation not performed")
    else:
        result = run_experiment(output_dir=arguments.output_dir,
                                gas_file=arguments.gas_file)
        print(f"M5: {result['rows_written']} paired strategy runs, "
              f"{result['figure_count']} figures, "
              f"reconciled={result['all_reconciliation_differences_zero']}")


if __name__ == '__main__':
    main()
