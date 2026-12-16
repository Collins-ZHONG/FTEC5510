# 90-second voiceover script

Voice: **en-US-AvaNeural** (English, female). One continuous track `narration-90s.mp3`, 90.0 s exactly, aligned to the seven scenes of `demo.html`.

| Time | Scene | Narration |
|---|---|---|
| 00:00–00:10 | 01 · Mandate | Meet Maya, an AI agent. Her owner signs a mandate: one hundred cap, fifteen per purchase, two providers. EIP-191 signed, not stored. |
| 00:10–00:26 | 02 · Authorize | Maya buys as she works: seven data calls at two, three compute calls at fifteen — fifty-nine total. Each intent is checked against the mandate and reserved atomically with an idempotency key. Replay it: existing record, no second charge. |
| 00:26–00:42 | 03 · Prove | Before executing, the gateway checks the provider's signed quote. After executing, the provider signs a receipt bound to the intent digest. Only a matching delivered receipt becomes payable. Forged receipts are rejected on the spot. |
| 00:42–00:58 | 04 · Net | Now settlement. Paying separately costs seven hundred ninety-three thousand gas across ten transactions. Aggregate by payee: one transaction, same fifty-nine units, one hundred thirty thousand gas. Saved: eighty-three point six percent. |
| 00:58–01:12 | 05 · Schedule | Timing matters as much as netting. The scheduler weighs gas price, arrivals and outstanding budget together. Under a tight sixty-unit cap, liquidity-aware waiting completes ninety-two percent of purchases. Without it: fifty-three. |
| 01:12–01:23 | 06 · Recover | Now the costly failure. Cut the gateway after delivery, before the chain write. Payment stays uncertain, budget reserved. Restart replays the same transaction once. |
| 01:23–01:30 | 07 · Reconcile | Ten purchases, two providers, one settlement. Four books agree: fifty-nine. Difference: zero. |
