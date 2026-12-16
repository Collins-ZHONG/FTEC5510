# 90-Second Interactive Demo — "One agent. Ten purchases. One settlement."

A single-file, offline, presenter-driven demo for the **FTEC5510 Group 18** agent-payment project.
It tells one continuous story in **90 seconds** and uses real artefacts from this repository
(`outputs/`, `core/`, `contracts/`, `services/`) as its numbers, states and trust boundaries.

> 新版网站入口见 [`../../site/`](../../site/)：`site/demo.html` 在本页基础上加入了 90 秒英文女声配音（`Voice: On/Off`），`site/sandbox.html` 可自由点击完成多笔交易。

## Run it

No build step, no network, no dependencies:

```bash
# option 1 — open the file directly
open scripts/demo/index.html          # macOS
xdg-open scripts/demo/index.html      # Linux
start scripts\\demo\\index.html        # Windows

# option 2 — serve locally (recommended for a projector / second screen)
python3 -m http.server 8000 --directory scripts/demo
# then open http://localhost:8000
```

Best viewed at **1280×720 or larger** (16:9). All visuals are CSS/DOM — no external fonts, images or CDN.

## Controls

| Control | What it does |
|---|---|
| **Play 90s** / `Space` | Starts or pauses the fixed 90-second timeline; every scene auto-runs its own interaction |
| **Restart** | Rewinds to 00:00 and resets every state |
| Scene chips (footer) / `←` `→` | Jump between the seven scenes; each scene is fully interactive on its own |
| Anything on screen | The audience can click it while paused — signing, releasing intents, forging a receipt, toggling netting and liquidity-awareness, cutting the gateway, verifying reconciliation |

The clock is authoritative: if playback is paused, the timeline pauses. Manual clicks never break the
scripted sequence — they simply run the same action earlier.

## The 90-second storyboard

| Time | Scene | On screen | Interaction | The claim it proves |
|---|---|---|---|---|
| 00:00–00:10 | 01 Mandate | Owner mandate card: cap 100, per-tx 15, allow-list, expiry | Drag the cap, **Sign mandate** (EIP-191) | Authority is signed, scoped and revocable — not a stored credential |
| 00:10–00:26 | 02 Authorize | 10 intents (7×data 2.00, 3×compute 15.00 = 59.00) admitted as `Reserved` | **Release 10 intents**, **Replay intent-m2-04** | One policy gate + atomic reservation + idempotency: retries never double-charge |
| 00:26–00:42 | 03 Prove | Provider-signed receipts; forged receipt rejected | **Forge a receipt**, **Let providers deliver** | Only a matching `DELIVERED` receipt moves `Reserved → Payable`; forgery blocked |
| 00:42–00:58 | 04 Net | 10 tx / 793,606 gas vs 1 tx / 130,347 gas | Toggle **Individual ↔ Aggregate by payee** | Payee aggregation cuts gas by **83.6%** on the same workload |
| 00:58–01:12 | 05 Schedule | 4 metrics under a tight cap (60) | Toggle **Liquidity-aware** off/on | Completion 92.4% vs 53.5% — liquidity must override the gas trade-off |
| 01:12–01:23 | 06 Recover | Crash after delivery, before chain write; `DeliveryUncertain` | **Cut the gateway**, **Restart & recover** | Persisted intent + signed evidence + idempotent replay → no double charge |
| 01:23–01:30 | 07 Reconcile | Four books all read 59.00 | **Verify reconciliation** | Owner debit = ledger = chain events = provider credits, **Δ 0.00** |

The spoken narration for each scene is in [`SPEAKER_SCRIPT.md`](SPEAKER_SCRIPT.md) (English lines + Chinese cues).

## Where the numbers come from (not invented)

| Demo element | Source in this repo |
|---|---|
| EIP-191 mandate, typed records, policy checks | `core/models.py`, `core/crypto.py`, `core/policy_guard.py` |
| Atomic reserve, idempotency key, `Reserved → Payable → Batched → Submitted → Settled` | `core/ledger_db.py`, `core/schema.sql` |
| Signed quotes / receipts, `DeliveryUncertain`, forged-receipt rejection | `services/mock_services.py`, `outputs/v3_m1_summary.json` |
| 10 purchases → 1 batch, 2 payees (data 14 + compute 45 = 59), 793,606 → 130,347 gas | `outputs/v3_m2/ten_purchase.json`, `outputs/v3_m2/gas/gas_comparison.json` |
| 92.4% vs 53.5% completion, P95 4.9s vs 13.3s, 60-unit cap, bursty load, 30 paired seeds | `outputs/strategy_summary.json` (`bursty_tight_cap`, `lsm_adaptive` vs `lsm_no_liquidity`) |
| Six fault cases, replay of persisted signed tx, four-party reconciliation | `outputs/v3_m4/summary.json`, `outputs/v3_m4/cases/` |
| Δ 0.00 reconciliation identities | `outputs/interim_summary.json`, `outputs/v3_m2/ten_purchase.json` |

Numbers are **not** re-computed by the page: they are frozen literals taken from the committed JSON so the
demo can never drift from the evidence. Addresses and hashes are shortened for legibility
(e.g. `0xacc7…b222` is a prefix/suffix of the real `tx_hash` in `ten_purchase.json`).

## Honest boundaries (keep these in mind when presenting)

- This page is a **narrative visualiser**, not the running gateway. It replays the state transitions and
  measurements recorded by the Python implementation and Py-EVM experiments in this repository.
- Gas figures are **Py-EVM estimates** (Solidity 0.8.20, optimizer 200 runs), not mainnet measurements —
  the same caveat as `outputs/v3_m2/gas/gas_comparison.json`.
- The M5 scheduling numbers are **event-simulation** results over 30 paired seeds, with gas fitted from
  the M2 receipts; they are labelled as such in `outputs/strategy_summary.json`.
- The mandate card uses a shortened illustrative owner/agent address; the signature box animates an
  illustrative hex string. No key, signature or transaction is produced by the browser.

## Files

```
scripts/demo/
├── index.html           # the whole demo: markup, styles, timeline engine, interactions
├── README.md            # this file
└── SPEAKER_SCRIPT.md    # timed narration (EN) + 中文提示 + Q&A backup numbers
```
