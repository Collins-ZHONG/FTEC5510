# 75-second voiceover script (implementability cut)

Voice: **en-US-AvaNeural** (English, female). One continuous track `narration-75s.mp3`, 75.0 s exactly, aligned to the seven scenes of `demo.html`.

| Time | Scene | Narration |
|---|---|---|
| 00:00–00:08 | 01 · Mandate | This is live code, not a slide: the owner signs a real EIP-191 mandate, scoped to one agent, one cap, two providers. |
| 00:08–00:18 | 02 · Authorize | Ten signed intents hit the real gateway: policy-checked, then reserved atomically in SQLite. Replaying one returns the existing record, so there is no second charge. |
| 00:18–00:30 | 03 · Prove | Providers return receipts signed over each intent digest. A forged receipt is rejected by the verifier on the spot; only verified deliveries become payable. |
| 00:30–00:42 | 04 · Net | On a real EVM: ten settlements cost 793,606 gas. One aggregated batch settles 59 for 130,359 — 83.6% saved. |
| 00:42–00:54 | 05 · Schedule | The scheduler runs thirty paired bursty traces: 92.4% completion under a sixty-unit cap, versus 53.5% without liquidity awareness. |
| 00:54–01:06 | 06 · Recover | We actually kill the gateway after delivery, before the chain write. Restart recovers from persisted evidence and replays the same transaction exactly once. |
| 01:06–01:15 | 07 · Reconcile | Owner, ledger, chain events and provider credits all read fifty-nine. Difference: zero. Every number here comes from code in this repository. |

Narration leads with what is running and what was measured (live code, real EVM, 30-trace scheduler, crash recovery, four-book reconciliation); the generic workflow is left to the preceding slides.
