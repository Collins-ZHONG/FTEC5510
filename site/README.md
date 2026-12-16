# Agent Payment Rails — project website

Static, dependency-free website for the **FTEC5510 Group 18** agent-payment project. Everything runs offline from this folder.

## Pages

| File | What it is |
|---|---|
| `index.html` | Landing page: the four guarantees, interactive architecture, embedded 75-second demo, evidence table, honest boundaries |
| `demo.html` | The 75-second guided demo (7 scenes) with synced English voiceover |
| `sandbox.html` | “Settle a transaction yourself” — click through the full flow with the mouse; repeatable runs with session history |
| `assets/narration-75s.mp3` | 75.0-second English female voiceover (en-US-AvaNeural), one continuous track aligned to the demo timeline |
| `assets/voiceover-script.md` | Narration transcript with per-scene timings |

## Run it

```bash
# from the repository root (real-time backend + static site)
python3 scripts/live_server.py 8000
# open http://localhost:8000/demo.html
```

`scripts/live_server.py` serves this folder and exposes `/api/*`. In `demo.html`, every scene action is a live request to the real project code:

| Scene | Live backend call | Real work performed |
|---|---|---|
| 01 Mandate | `POST /api/mandate` | EIP-191 signature by the owner key, persisted with `LedgerDB.register_mandate` |
| 02 Authorize | `POST /api/authorize`, `/api/authorize/replay` | 10 signed intents admitted and reserved atomically in SQLite; idempotent replay returns the existing record |
| 03 Prove | `POST /api/prove/forge`, `/api/prove/deliver` | Forged receipt rejected by `verify_service_receipt`; signed mock providers deliver and only verified receipts become `Payable` |
| 04 Net | `POST /api/net` | Settlement window created, `settleBatch` executed on an in-process Py-EVM (Solidity 0.8.20); individual mode measured on a fresh identical EVM |
| 05 Schedule | `POST /api/schedule` | 30 paired bursty traces simulated live through the LSM scheduler (liquidity-aware vs no-liquidity) |
| 06 Recover | `POST /api/recover/cut`, `/api/recover/restart` | Gateway crash after provider delivery, then `recover_all()` over a fresh SQLite connection replays the batch once |
| 07 Reconcile | `POST /api/reconcile` | Four books compared from ledger, chain balances, chain events and provider credits (Δ 0) |

The header badge shows **LIVE · Py-EVM** when connected. Because every scene really settles a window, the live aggregate gas is measured per run (typically 130,359 vs the frozen 130,347 benchmark — calldata bytes differ slightly).

`demo.html` needs the API; opening it via a plain static server shows **LIVE error**. The static sandbox page still works offline. `assets/demo-75s*.mp4` are recordings of the live demo timeline.

## The sandbox

1. Pick a workload — **Starter** (5 purchases, 36.00), **Maya** (10 purchases, 59.00) or **Scale** (50 purchases, 295.00); all with two payees.
2. **Sign mandate** — EIP-191 style signed authorisation, cap / per-tx limit / allow-list bound to Maya.
3. **Release intents** — policy guard checks, atomic reservation, then **Replay last intent** shows the idempotency hit.
4. **Forge a receipt** (rejected) or **Let providers deliver** (signed `DELIVERED` receipts → `Payable`).
5. **Settle** — individual vs aggregate by payee; the bars use the committed Py-EVM gas figures (e.g. 10 purchases: 793,606 → 130,347, −83.6%).
6. **Verify four books** — owner debit = ledger = chain events = provider credits, Δ 0.00; the run is appended to the session history.

Completed runs stay in the page’s history table (session only; nothing is persisted server-side). Buttons reset cleanly for the next run.

## Voiceover

- Voice: `en-US-AvaNeural` (Edge TTS), one clip per scene padded to the scene slot (10/16/16/16/14/11/7 s), concatenated and loudness-normalised to −16 LUFS. Total **75.0 s**.
- In `demo.html`, **Voice: On/Off** toggles the narration; **Play 75s** starts the clock and the audio together; pausing or seeking a scene keeps them in sync.

## Numbers and sources

All figures on the site come from committed artefacts: `outputs/v3_m2/gas/gas_comparison.json`, `outputs/v3_m2/ten_purchase.json`, `outputs/strategy_summary.json`, `outputs/v3_m4/summary.json`, `outputs/v3_m1_summary.json`, `outputs/interim_summary.json`. When served by `scripts/live_server.py`, the 7-scene demo executes the real Python gateway, ledger, scheduler and contracts; the sandbox page stays a client-side simulation. Gas figures are Py-EVM estimates; scheduling numbers are event-simulation results over 30 paired seeds.

- `video.html` — 75s video walkthrough page: captioned player with 7 clickable scene chapters, written intro, and a scene → backend-call table.

## Implementation-plan demo (80s, captions, no voiceover)

- `demo80.html` + `scripts/demo80_server.py` — three fixed purchases (Data 2, Compute 15, Data 2 = 19), tamper probe, lost-response recovery, one window (Data 4 / Compute 15), replay rejection and four-book reconciliation, all against real SQLite + Py-EVM.
- Run: `python3 scripts/demo80_server.py 8001` → `http://localhost:8001/demo80.html`
- Video: `assets/demo-80s-subtitled.mp4` (80s, burned-in captions, no audio), `assets/demo-80s.mp4`, `assets/demo-80s-en.srt` / `.ass`.
