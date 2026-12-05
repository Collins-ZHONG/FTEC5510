# Full Version Experiment Protocol

## Frozen Workloads

Each workload contains 1,000 purchases. Use paired seeds `1..30`; every
settlement policy receives the identical trace for a given workload and seed.

| Regime | Arrival process |
|---|---|
| Steady | Poisson, 2.0 requests/second |
| Sparse | Poisson, 0.15 requests/second |
| Bursty | Repeating 20-second periods at 5.0 requests/second and 40-second periods at 0.1 requests/second |

Provider/service selection is seeded at 50% Data and 50% Compute. Prices are 2
and 15 minor units respectively. All policies share the generated arrival
times, provider choices, prices, and successful-delivery outcomes. The default
confirmation delay is 2 seconds and is applied equally to all policies.

Use enough prefunding and session budget to cover the complete generated trace.
Set `admission_cap=300` to isolate outstanding-liquidity pressure from total
budget exhaustion. A request that cannot reserve under the cap is queued until
capacity is released; set the maximum admission queue wait to `15s` and count
the request as rejected only when that deadline expires.

## Policy Parameters

| Policy | Normal trigger |
|---|---|
| Per-purchase | Submit each payable purchase immediately |
| Fixed-count | Submit at `K=10` purchases |
| Fixed-interval | Flush the eligible provider queue every `T=6s` |
| Adaptive | Target batch size derived from calibrated batch Gas and target Gas per purchase; EWMA arrival rate with `alpha=0.3` |

Every policy also observes `Wmax=15s`, confirmation allowance `delta_conf=2s`,
and `Amax=200`. Submit when the target count or amount is reached, or by the
oldest payable item's deadline `payable_at + Wmax - delta_conf`. Adaptive may
flush earlier when its arrival estimate predicts that the target batch size
will not be reached before that deadline. Prediction cannot defer a safety
trigger.

Tune policy settings only on separate calibration traces. The 30 evaluation
seeds are not used for tuning. The ablation disables only Adaptive's arrival
prediction; all other settings and traces remain unchanged.

## Gas Calibration and Metrics

Measure actual local EVM Gas using the provider-aggregated contract for batch
sizes `1`, `5`, `10`, and `50`, with compiler version, optimizer settings,
initial storage state, and successful-transaction inclusion rules recorded.
Fit the simulator's batch cost model from these measurements. Simulated Gas is
not reported as an on-chain measurement.

For each policy, regime, and seed, record settlement transaction count, total
Gas, Gas per purchase, P50/P95 settlement wait, peak outstanding amount,
completed/delayed/rejected request rates, and reconciliation difference.
Report means and paired 95% confidence intervals across 30 seeds. Preserve
seed-level CSV rows and the complete JSON run configuration so charts can be
regenerated.

## Output and Acceptance

Primary outputs are `outputs/strategy_runs.csv`,
`outputs/strategy_summary.json`, and charts under `outputs/figures/`. A run is
valid only when all policies consume identical traces, accounting differences
are zero, outstanding never exceeds the cap, and the configuration plus seed
level data are saved.
