# v3 M2 清分与 Gas 验收

依据 `v3_创新实施与验收计划.md` 的步骤 3–4。本文记录实际实现及本地 Py-EVM 验收口径。

## 清分与账本映射

`net_payable_entries(window_id, mandate_id, entries)` 仅接受同一会话、v3 `Payable`、金额为正且带已验证 `DELIVERED` 回执的明细。纯函数的 `verified_receipt` 标志只供调用约定；真正的信任检查由 `LedgerDB.create_settlement_window()` 在 SQLite 写事务中从账本读取 M1 原件并重验签名、身份、绑定及结果摘要完成。调用方不能提供付款金额、收款方或回执哈希来替代账本证据。

摘要采用 `digest_json` 的规范 JSON 编码：

```json
{"version":"v3-payee-netting-1","window_id":"...","mandate_id":"...","items":[{"intent_id":"...","provider_id":"...","payee":"0x...","amount":2,"receipt_hash":"0x..."}]}
```

`items` 按 `intent_id` 排序，`payee` 为小写规范地址；`receipt_hash` 是完整签名回执 JSON 的 SHA-256。聚合项按收款地址排序，并记录 `event_index`。窗口表、Provider/收款方子批次、逐笔映射在同一事务内创建。`window_items.intent_id` 为主键，防止同一意图改换窗口或子批次再次入账。直接推进窗口子批次会被拒绝。

网关从可信 EVM 客户端取得成功交易及事件，传入 `mark_window_submitted()`；账本核对会话、窗口链上 ID、每项收款方和金额。`mark_window_settled()` 一次推进所有付款与子批次。链上合约只验证网关身份、会话预算和 batch ID 防重放，**不验证链下摘要或映射**。M4 才负责崩溃后的自动状态恢复。

## 固定十笔验收

`python -m experiments.run_m2_check` 使用 7 笔 Data 各 2 分、3 笔 Compute 各 15 分，预期一个窗口、两个子批次、两个链上收款项 14/45 分，合计 59 分。`outputs/v3_m2/ten_purchase.json` 保存十份完整签名证据、可信验签地址、原始链上回执、聚合事件、窗口明细映射与对账结果。会话预算 80 分，结算后剩余 21 分；账本、Owner 扣款、两个收款方余额和事件总额差额须为 0。

## Gas 对照口径

`python -m experiments.bench_m2_gas` 对笔数 1、5、10、50 和不超过笔数的收款方数 1、2、5、10 进行扫描。每组固定清单在三个独立全新 Py-EVM 链上分别采用逐笔、普通一次数组批量、聚合后一次数组批量，保证合约、优化器、初始化顺序及完整付款金额一致。只计成功结算交易 Gas；部署、充值和建会话的回执及 Gas 单列。输出 `outputs/v3_m2/gas/gas_comparison.json` 和从该数据生成的 `gas_comparison.svg`。节省率分别相对逐笔与普通批量计算，未预设效果数字；合约循环成本随聚合后的收款方数增长。

Gas 扫描的清单按每十笔 7 个金额 2、3 个金额 15 生成，收款方按序轮转；它与上面的十笔签名场景金额模式相同，但收款方分配不同。每组的三方案始终使用同一份完整清单。`python -m experiments.verify_m2_gas` 可不重跑链，从保存的回执重算 12 组指标。

本地实测摘录（Gas 仅含成功结算交易；完整 12 组及逐笔回执见 JSON）：

| 采购笔数 / 收款方数 | 逐笔总 Gas | 普通批量总 Gas | 聚合总 Gas | 聚合相对逐笔节省 | 聚合相对普通批量节省 |
|---|---:|---:|---:|---:|---:|
| 10 / 2 | 793,606 | 165,127 | 130,347 | 83.58% | 21.06% |
| 10 / 10 | 930,394 | 340,315 | 340,315 | 63.42% | 0.00% |
| 50 / 2 | 3,782,030 | 338,967 | 130,347 | 96.55% | 61.55% |
| 50 / 10 | 3,918,770 | 514,107 | 340,315 | 91.32% | 33.80% |

这些百分比只适用于各自清单和合约配置。若每笔都对应不同收款方，聚合不会减少数组项；50/2 的 96.55% 是相对 50 笔单独上链的结果，不能作为所有负载的通用收益。

本地复现：

```powershell
.venv/Scripts/python.exe -m pytest -q
.venv/Scripts/python.exe -m experiments.run_m2_check
.venv/Scripts/python.exe -m experiments.bench_m2_gas
.venv/Scripts/python.exe -m experiments.verify_m2_gas
```
