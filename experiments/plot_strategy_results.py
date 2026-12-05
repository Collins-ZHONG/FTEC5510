"""Rebuild M5 strategy figures from strategy_summary.json."""

import json
import math
from pathlib import Path
from xml.sax.saxutils import escape
import csv


POLICY_ORDER = (
    'per_purchase', 'fixed_count', 'fixed_interval', 'original_adaptive',
    'gross_batch', 'lsm_adaptive', 'lsm_no_prediction',
    'lsm_no_liquidity', 'lsm_no_gas',
)
SHORT = {
    'per_purchase': 'PP', 'fixed_count': 'FC', 'fixed_interval': 'FI',
    'original_adaptive': 'OA', 'gross_batch': 'GB', 'lsm_adaptive': 'LSM',
    'lsm_no_prediction': 'NoP', 'lsm_no_liquidity': 'NoL', 'lsm_no_gas': 'NoG',
}
COLORS = ('#7b4f9d', '#5576a6', '#4c9290', '#9a7438', '#8f5c52',
          '#3f704d', '#ad658b', '#6b7785', '#c18d46')


def _display(metric: str, value: float) -> float:
    return value * 100 if metric in {'completed_rate', 'delayed_rate', 'rejected_rate'} else value


def render_metric(summary: dict, metric: str, output: Path) -> None:
    scenario_names = list(summary['scenarios'])
    width, height = 1320, 1115
    panel_w, panel_h = 420, 330
    margin_x, margin_y = 34, 88
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
             f'viewBox="0 0 {width} {height}">',
             '<rect width="100%" height="100%" fill="#ffffff"/>',
             f'<text x="35" y="36" font-family="Arial" font-size="22" fill="#24302d">'
             f'{escape(summary["metric_labels"][metric])}</text>',
             '<text x="35" y="58" font-family="Arial" font-size="12" fill="#58625e">'
             'Mean across 30 paired seeds; error bars show 95% confidence intervals</text>']
    for scenario_index, scenario_name in enumerate(scenario_names):
        column, row = scenario_index % 3, scenario_index // 3
        x0, y0 = margin_x + column * panel_w, margin_y + row * panel_h
        panel = summary['scenarios'][scenario_name]
        values = [_display(metric, panel['policies'][policy]['metrics'][metric]['mean'])
                  for policy in POLICY_ORDER]
        lows = [_display(metric, panel['policies'][policy]['metrics'][metric]['ci95_low'])
                for policy in POLICY_ORDER]
        highs = [_display(metric, panel['policies'][policy]['metrics'][metric]['ci95_high'])
                 for policy in POLICY_ORDER]
        maximum = max(highs, default=1.0)
        minimum = min(0.0, min(lows, default=0.0))
        span = max(maximum - minimum, 1e-9)
        plot_x, plot_y = x0 + 42, y0 + 42
        plot_w, plot_h = panel_w - 62, panel_h - 106
        parts.append(f'<text x="{x0 + 4}" y="{y0 + 18}" font-family="Arial" '
                     f'font-size="15" font-weight="bold" fill="#26312e">{escape(scenario_name)}</text>')
        parts.append(f'<line x1="{plot_x}" y1="{plot_y + plot_h}" x2="{plot_x + plot_w}" '
                     f'y2="{plot_y + plot_h}" stroke="#79827f"/>')
        parts.append(f'<line x1="{plot_x}" y1="{plot_y}" x2="{plot_x}" '
                     f'y2="{plot_y + plot_h}" stroke="#79827f"/>')
        for tick in range(5):
            fraction = tick / 4
            tick_value = minimum + span * fraction
            tick_y = plot_y + plot_h - fraction * (plot_h - 10)
            parts.append(f'<line x1="{plot_x}" y1="{tick_y:.1f}" '
                         f'x2="{plot_x + plot_w}" y2="{tick_y:.1f}" '
                         f'stroke="#e4e8e6" stroke-width="1"/>')
            parts.append(f'<text x="{plot_x - 5}" y="{tick_y + 3:.1f}" text-anchor="end" '
                         f'font-family="Arial" font-size="9" fill="#58625e">{tick_value:.2f}</text>')
        bar_step = plot_w / len(POLICY_ORDER)
        bar_w = min(22, bar_step * 0.68)
        for index, policy in enumerate(POLICY_ORDER):
            value, low, high = values[index], lows[index], highs[index]
            bar_h = (value - minimum) / span * (plot_h - 10)
            bx = plot_x + index * bar_step + (bar_step - bar_w) / 2
            by = plot_y + plot_h - bar_h
            parts.append(f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" '
                         f'height="{bar_h:.1f}" fill="{COLORS[index]}"/>')
            cy_low = plot_y + plot_h - (low - minimum) / span * (plot_h - 10)
            cy_high = plot_y + plot_h - (high - minimum) / span * (plot_h - 10)
            cx = bx + bar_w / 2
            parts.append(f'<line x1="{cx:.1f}" y1="{cy_high:.1f}" x2="{cx:.1f}" '
                         f'y2="{cy_low:.1f}" stroke="#26312e" stroke-width="1"/>')
            parts.append(f'<line x1="{cx - 3:.1f}" y1="{cy_high:.1f}" '
                         f'x2="{cx + 3:.1f}" y2="{cy_high:.1f}" stroke="#26312e"/>')
            parts.append(f'<line x1="{cx - 3:.1f}" y1="{cy_low:.1f}" '
                         f'x2="{cx + 3:.1f}" y2="{cy_low:.1f}" stroke="#26312e"/>')
            parts.append(f'<text x="{cx:.1f}" y="{plot_y + plot_h + 17}" text-anchor="middle" '
                         f'font-family="Arial" font-size="9" fill="#35403c">{SHORT[policy]}</text>')
        parts.append(f'<text x="{plot_x + plot_w / 2:.1f}" y="{plot_y + plot_h + 35}" '
                     f'text-anchor="middle" font-family="Arial" font-size="10" fill="#58625e">'
                     f'{escape(summary["metric_units"][metric])}</text>')
    parts.append('<text x="35" y="1090" font-family="Arial" font-size="10" fill="#58625e">'
                 'Scenario suffix _dynamic_gas: 1x→3x→1x controlled profile; _tight_cap: admission_cap=60. '
                 'Gas values are simulated from M2 receipts.</text>')
    parts.append('</svg>')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(''.join(parts), encoding='utf-8')


def render_all(summary_path: str | Path, output_dir: str | Path) -> list[Path]:
    summary_path, output_dir = Path(summary_path), Path(output_dir)
    summary = json.loads(summary_path.read_text(encoding='utf-8'))
    metrics = summary['metric_labels']
    paths = []
    for metric in metrics:
        path = output_dir / f'{metric}.svg'
        render_metric(summary, metric, path)
        paths.append(path)
    return paths


def rebuild_from_csv(csv_path: str | Path, summary_path: str | Path,
                     output_dir: str | Path) -> tuple[dict, list[Path]]:
    """Regenerate the summary and every figure directly from the seed-level CSV."""
    from experiments.run_m5_strategy import summarize

    integer_fields = {
        'seed', 'request_count', 'settlement_transaction_count',
        'simulated_gas_total', 'peak_outstanding_amount', 'admission_cap',
        'completed_count', 'delayed_completed_count', 'rejected_count',
        'settled_amount', 'session_cap', 'reconciliation_difference',
        'duplicate_settlement_count', 'missing_settlement_count',
        'terminal_request_count',
    }
    rows = []
    with Path(csv_path).open(newline='', encoding='utf-8') as stream:
        for source in csv.DictReader(stream):
            row = dict(source)
            for field, value in tuple(row.items()):
                if field in integer_fields:
                    row[field] = int(value)
                elif field not in {'scenario', 'regime', 'fee_condition', 'cap_condition',
                                   'policy', 'policy_label', 'trace_sha256'}:
                    row[field] = float(value)
            rows.append(row)
    summary = summarize(rows)
    summary_path = Path(summary_path)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, indent=2), encoding='utf-8')
    return summary, render_all(summary_path, output_dir)


if __name__ == '__main__':
    root = Path(__file__).resolve().parents[1]
    _, results = rebuild_from_csv(root / 'outputs' / 'strategy_runs.csv',
                                  root / 'outputs' / 'strategy_summary.json',
                                  root / 'outputs' / 'figures')
    print(f'Rebuilt {len(results)} strategy figures')
