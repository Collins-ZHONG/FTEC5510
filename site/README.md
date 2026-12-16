# Agent Payment Rails — project website

Static, dependency-free website for the **FTEC5510 Group 18** agent-payment project. Everything runs offline from this folder.

## Pages

| File | What it is |
|---|---|
| `index.html` | Landing page: the four guarantees, interactive architecture, embedded 90-second demo, evidence table, honest boundaries |
| `demo.html` | The 90-second guided demo (7 scenes) with synced English voiceover |
| `sandbox.html` | “Settle a transaction yourself” — click through the full flow with the mouse; repeatable runs with session history |
| `assets/narration-90s.mp3` | 90.0-second English female voiceover (en-US-AvaNeural), one continuous track aligned to the demo timeline |
| `assets/voiceover-script.md` | Narration transcript with per-scene timings |

## Run it

```bash
# from the repository root
python3 -m http.server 8000 --directory site
# open http://localhost:8000
```

Opening `site/index.html` directly from disk also works; the iframe and audio use relative paths.

## The sandbox

1. Pick a workload — **Starter** (5 purchases, 36.00), **Maya** (10 purchases, 59.00) or **Scale** (50 purchases, 295.00); all with two payees.
2. **Sign mandate** — EIP-191 style signed authorisation, cap / per-tx limit / allow-list bound to Maya.
3. **Release intents** — policy guard checks, atomic reservation, then **Replay last intent** shows the idempotency hit.
4. **Forge a receipt** (rejected) or **Let providers deliver** (signed `DELIVERED` receipts → `Payable`).
5. **Settle** — individual vs aggregate by payee; the bars use the committed Py-EVM gas figures (e.g. 10 purchases: 793,606 → 130,347, −83.6%).
6. **Verify four books** — owner debit = ledger = chain events = provider credits, Δ 0.00; the run is appended to the session history.

Completed runs stay in the page’s history table (session only; nothing is persisted server-side). Buttons reset cleanly for the next run.

## Voiceover

- Voice: `en-US-AvaNeural` (Edge TTS), one clip per scene padded to the scene slot (10/16/16/16/14/11/7 s), concatenated and loudness-normalised to −16 LUFS. Total **90.0 s**.
- In `demo.html`, **Voice: On/Off** toggles the narration; **Play 90s** starts the clock and the audio together; pausing or seeking a scene keeps them in sync.

## Numbers and sources

All figures on the site come from committed artefacts: `outputs/v3_m2/gas/gas_comparison.json`, `outputs/v3_m2/ten_purchase.json`, `outputs/strategy_summary.json`, `outputs/v3_m4/summary.json`, `outputs/v3_m1_summary.json`, `outputs/interim_summary.json`. The site is a narrative visualiser of the Python gateway, ledger, scheduler and contracts — not the running gateway. Gas figures are Py-EVM estimates; scheduling numbers are event-simulation results over 30 paired seeds.
