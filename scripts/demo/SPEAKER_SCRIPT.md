# Speaker script — 90 seconds, seven scenes

Total: **01:30**. Speak ~140–150 words per minute; each scene's line is 24–36 words, so it fits the slot
with room to breathe. The page auto-advances; the bracketed cues are the on-screen interaction, which
runs by itself but is better when you click it yourself while talking.

---

### 00:00–00:10 · Scene 01 — Mandate
**Screen:** owner mandate card, cap slider at 100, `Sign mandate`.
**Cue:** drag the slider once, then click **Sign mandate**.

> "Meet Maya, an AI research agent. Her owner signs a mandate: spend up to one hundred, at most fifteen
> per purchase, at only two approved providers. It is an EIP-191 signature — not a stored credential.
> The budget is hers, and only hers."

中文提示：先点“这是一张不是密码的授权书”。抓住两个词——**signed mandate**、**EIP-191**——考官/听众记住的是“agent 拿到的不是卡号，而是一段可撤销的授权”。

---

### 00:10–00:26 · Scene 02 — Authorize
**Screen:** ten tiles go `DRAFT → RESERVED`, budget 100 → 41.
**Cue:** click **Release 10 intents**, then **Replay intent-m2-04**.

> "Maya buys as she works: seven data calls at two, three compute calls at fifteen — fifty-nine in total.
> Every intent is checked against the mandate, then admitted in one SQLite write transaction with an
> idempotency key. Replay the same request: the existing record comes back. No second charge."

中文提示：强调 **idempotency**（幂等）——重复请求不会重复扣款；`Reserved` 已经占住额度，不是“先花再审”。

---

### 00:26–00:42 · Scene 03 — Prove
**Screen:** forged receipt flashes red and is rejected; ten signed receipts advance tiles to `PAYABLE`.
**Cue:** click **Forge a receipt** (red), pause a beat, then **Let providers deliver**.

> "Before executing, the gateway checks the provider's signed quote. After executing, the provider signs a
> receipt tied to the exact intent digest. Only a matching DELIVERED receipt turns a reservation into a
> payable. A forged one — wrong payee, wrong signer — is rejected on the spot."

中文提示：一句话点题——“**proof, not promises**”。伪造回执被拒，支付停在 `Reserved`，不会因为“看起来送到了”就放款。

---

### 00:42–00:58 · Scene 04 — Net
**Screen:** two bars, 10 tx / 793,606 gas vs 1 tx / 130,347 gas, `−83.6%`.
**Cue:** toggle **Individual ↔ Aggregate by payee** once each way.

> "Now settlement. Paying each purchase separately costs seven hundred ninety-three thousand gas across
> ten transactions. Aggregate by payee: one transaction for the same fifty-nine units — one hundred thirty
> thousand gas. Eighty-three point six percent saved. Same payees, same money."

中文提示：把“规模效应”说出来——成本从 **linear in purchases** 变成 **linear in payees**，采购笔数越多优势越大（50 笔时节省 96.6%，可作 Q&A 备用数字）。

---

### 00:58–01:12 · Scene 05 — Schedule
**Screen:** completed 92.4% with liquidity-aware on; toggle off → 53.5%, P95 wait 13.3s.
**Cue:** click the toggle off, let the red state land, then click it back on.

> "Timing matters as much as netting. The scheduler weighs gas price, arrival rate and outstanding budget
> together. Under a tight sixty-unit cap, liquidity-aware waiting completes ninety-two percent of purchases.
> Switch that awareness off, and completion collapses to fifty-three percent."

中文提示：这页反驳“只要省 gas 就行”——批得越狠、等得越久，额度被占住，很多单永远发不出去。**completion 优先于 fee**。

---

### 01:12–01:23 · Scene 06 — Recover
**Screen:** state → `DeliveryUncertain`, budget still reserved; restart replays same tx `0xacc7…b222`.
**Cue:** click **Cut the gateway**, pause, then **Restart & recover**.

> "Now the failure that usually costs you money. Cut the gateway after the provider delivered, before the
> chain write. The payment stays Delivery-Uncertain and the budget stays reserved. On restart, the same
> signed transaction is replayed — once."

中文提示：这里讲“**did we pay, or not?**”这个最难的问题。答案是：签名交易在广播前已落库，重启先查链、必要时重放同一笔，**不会双付，也不会丢单**。

---

### 01:23–01:30 · Scene 07 — Reconcile
**Screen:** four books all 59.00, `Δ 0.00`, stamp `RECONCILED`.
**Cue:** click **Verify reconciliation**.

> "Ten purchases, two providers, one on-chain transaction. Owner debit, ledger, chain events and provider
> credits all read fifty-nine. Difference: zero. Auditable by construction — that is the point."

中文提示：收尾落在 **auditable by construction**，不要加新概念。最后半句放慢。

---

## Q&A backup numbers (from committed outputs)

| Question | Short answer | Source |
|---|---|---|
| "How much gas at 50 purchases?" | 3,782,030 → 130,347 gas (2 payees); −96.6% | `outputs/v3_m2/gas/gas_comparison.json` |
| "Why not just aggregate everything into one gross batch?" | Gross batch ignores payee ownership; payee aggregation saves a further 34,780 gas (21%) at 10 purchases / 2 payees and keeps per-payee sub-batches auditable (`window → sub-batch → event` mapping) | `outputs/v3_m2/ten_purchase.json` |
| "What if the scheduler is wrong under pressure?" | Liquidity pressure, hard count/amount caps and earliest deadline override the gas trade-off; ablations show removing liquidity-awareness drops completion to 53.5% | `outputs/strategy_summary.json` (`bursty_tight_cap`) |
| "What if a receipt is forged?" | Rejected unless signer is a registered provider, payee matches mandate allow-list, and intent digest + result hash match; payment stays `Reserved` | `outputs/v3_m4/cases/F-03.json` |
| "What if the process dies mid-flight?" | Six fault cases, four-party difference 0 in every case; persisted signed tx is replayed, never re-signed | `outputs/v3_m4/summary.json` |
| "Is the gas number real?" | Py-EVM (EthereumTesterProvider), Solidity 0.8.20, optimizer 200 runs — an estimate, not mainnet | `outputs/v3_m2/gas/gas_comparison.json` → `backend` |
| "Does the demo call the real system?" | No: it is a deterministic visualiser of committed artefacts; the real checks are `experiments/run_v3_check.py`, `run_m2_check.py`, `run_m3_check.py`, `run_m4_check.py` | `README.md` |

## Delivery notes

- The 90-second clock keeps running while you talk; if you need more time for a question, press `Space`
  to pause and `Space` again to resume — the timer stops with the animation.
- If a click is missed, nothing breaks: the timeline fires the same action at its scheduled second.
- If you only have 45 seconds, run Scenes 01, 04, 06, 07 by clicking the footer chips; they carry the
  argument (signed authority → netting → crash safety → reconciliation).
- The three numbers worth memorising: **59**, **−83.6%**, **Δ 0.00**; plus **92.4% vs 53.5%** if asked about scheduling.
