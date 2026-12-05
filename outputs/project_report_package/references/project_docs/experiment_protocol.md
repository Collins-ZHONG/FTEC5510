# Full Version Experiment Protocol

> The v3 innovation plan governs the final experiment. M3's deterministic
> decisions are specified in `v3_M3_联合调度验收.md`; the 1,000-purchase paired
> strategy evaluation is M5 work.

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

For the two stress families, repeat each of the three arrival regimes with a
controlled Gas multiplier profile and with a tighter `admission_cap=60`. The
dynamic Gas profile is `1x` during the first 25% of that trace's arrival
horizon, `3x` from 25% through 75%, then `1x`; it is a deterministic scenario,
not observed network pricing. Each policy in a paired seed sees the same trace
and the same profile clock. The session budget equals the total amount in the
full trace, so only the outstanding cap can delay or reject admission.

## Policy Parameters

| Policy | Normal trigger |
|---|---|
| Per-purchase | Submit each payable purchase immediately |
| Fixed-count | Submit at `K=10` purchases |
| Fixed-interval | Flush the eligible provider queue every `T=6s` |
| Original Adaptive | Provider-scoped EWMA arrival rule retained as a historical baseline |
| LSM-Adaptive | Session-wide payable queue; M2 Gas calibration, EWMA, liquidity occupancy, and dynamic fee multiplier |

Every policy also observes `Wmax=15s`, confirmation allowance `delta_conf=2s`,
and `Amax=200`. Submit when the target count or amount is reached, or by the
oldest payable item's deadline `payable_at + Wmax - delta_conf`. Adaptive may
flush earlier when its arrival estimate predicts that the target batch size
will not be reached before that deadline. Prediction cannot defer a safety
trigger.

Per-purchase calls settle each item independently. Fixed-count, fixed-interval
and Original Adaptive use provider-scoped gross arrays (no payee aggregation).
Gross-Batch runs the same M3 LSM-Adaptive decisions and submissions as the full
LSM configuration, but retains one array entry per purchase; this holds
scheduling constant when measuring the aggregation contribution. LSM and its
three ablations share the session-wide queue and aggregate by payee. The
Original Adaptive comparison is normalized to a ten-purchase target using a
200,000 Gas-equivalent batch target and 20,000 per-purchase target; no settings
were tuned on the evaluation seeds.

M3's LSM-Adaptive defaults are `K=10`, hard count `50`, `Amax=200`,
`Wmax=15s`, confirmation allowance `2s`, liquidity threshold `0.8`,
`alpha=0.3`, initial arrival rate `2/s`, and a 20,000 Gas-equivalent fee target
per purchase at multiplier 1. These are mechanism defaults, not M5-optimal
values. For M5 tune settings only on separate calibration traces; evaluation
seeds `1..30` are not used for tuning. The three independent ablations disable
EWMA prediction, liquidity-pressure flushing, and dynamic fee adjustment,
respectively. All retain admission-cap enforcement and hard deadlines.

## Gas Calibration and Metrics

M2 measures actual local EVM Gas with the unchanged `SettlementLedger.sol`
for purchase counts `1`, `5`, `10`, and `50` and different payee counts. For
each identical purchase list it uses three fresh chains: individual calls,
one gross array call, and one array call after payee aggregation. The source
hash, compiler version, optimizer, initial storage state, raw successful
transaction receipts and separate deployment/credit/session costs are saved in
`outputs/v3_m2/gas/gas_comparison.json`. `gas_comparison.svg` is derived from
those numbers. The contract loop scales with the number of aggregated payees.
For the later strategy experiment, fit the simulator's batch cost model from
these measurements. Simulated Gas is
not reported as an on-chain measurement.

For each policy, regime, and seed, record settlement transaction count, total
Gas, Gas per purchase, P50/P95 settlement wait, peak outstanding amount,
completed/delayed/rejected request rates, and reconciliation difference.
Report means and paired 95% confidence intervals across 30 seeds. Preserve
seed-level CSV rows and the complete JSON run configuration so charts can be
regenerated.

For the M5 simulation, every generated Provider delivery succeeds; admission
expiry is the only source of a rejected request. `completed_rate` is settled
requests / generated requests. `delayed_rate` is completed requests admitted
after their arrival / completed requests, so it is a subset of the completed
rate. Settlement wait is confirmation time minus payable/admission time and
includes the fixed 2-second confirmation delay, while admission waiting is
represented separately by `delayed_rate`. Gas per purchase divides simulated
Gas by all generated requests. The weighted fee index multiplies simulated
Gas units by the scenario multiplier at submission and is a relative cost
proxy, not a currency or a chain measurement.

In the dynamic-Gas scenario, LSM is awakened and reevaluates its global payable
queue at each multiplier transition (25% and 75% of the trace arrival horizon),
in addition to request and deadline events.

## Output and Acceptance

M4 fault validation uses `experiments.run_m4_check` and preserves six fixed
case records, raw chain receipts, recovery logs, JUnit XML and a run log under
`outputs/v3_m4/`. The same run checks the crash window in which a persisted
Gateway acceptance remains in `Reserved` after Provider execution; a signed
terminal result is recovered once, while missing status or query errors keep
the reservation. Its accounting separates `Settled`, `Cancelled` and unknown
delivery/chain states. Unknown amounts remain in the admission-cap occupancy.
Completed cases must reconcile SQLite settled amount, Owner debit, contract
session spend and Provider credit with difference zero. The local Py-EVM chain
stays in process during object restarts; external RPC recovery is a separate
deployment check. The deliberate changed-batch-ID attack is measured after the
F-06 completed-case reconciliation, since it demonstrates the contract's
semantic replay limit rather than a normal Gateway settlement.

Primary outputs are `outputs/strategy_runs.csv`,
`outputs/strategy_summary.json`, and charts under `outputs/figures/`. A run is
valid only when all policies consume identical traces, accounting differences
are zero, outstanding never exceeds the cap, and the configuration plus seed
level data are saved. `outputs/strategy_traces/` contains gzip-compressed
seed-level traces and their SHA-256 manifest. Rebuild the summary and figures
from the CSV with:

```powershell
.venv/Scripts/python.exe -m experiments.plot_strategy_results
```

`python -m experiments.run_m5_strategy --smoke` runs only an 80-purchase
mechanics check; it is not evaluation evidence.
