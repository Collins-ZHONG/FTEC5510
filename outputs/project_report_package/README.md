# FTEC5510 Group 18 Project Report Package

此文件夹汇集项目报告草稿、图表/逻辑图、M0–M5 原始数据与验收证据、相关开发文档、复现代码快照和合规附件模板。包内技术报告为中文报告草稿；姓名、学号、个人反思、诚信签名、VeriGuide 和最终教师验收需由小组补齐。演示和 slides 不在此包内。

## 快速入口

- `report/FTEC5510_Project_Report.docx`：可编辑技术报告。
- `report/FTEC5510_Project_Report_Source.md`：与 Word 报告对应的 Markdown 内容。
- `charts/`：M2 Gas 图与 M5 11 张 SVG 原图和 PNG 预览。
- `assets/diagrams/`：系统架构、支付生命周期、LSM 调度、恢复流程、M5 实验设计图（SVG + PNG）。
- `data/`：M0–M5 汇总、原始数据、回执、案例和复验材料；M5 保留 2,430 行 CSV、90 条压缩轨迹、完整配置和 manifest。
- `source_snapshot/`：本地项目源码、测试、实验脚本和依赖清单的快照。
- `references/`：项目计划、阶段验收文档和课程原始 PDF。
- `compliance/`：提交清单、AI 使用说明草稿、个人反思和诚信声明模板。
- `package_manifest.json`：包内所有文件 SHA-256、源路径、大小及打包时间。

## 已核验的项目结论

- M2 本地 Py-EVM：10 笔/2 收款方聚合结算 130,347 Gas；相对逐笔节省 83.58%，相对 Gross 节省 21.06%。
- M5：2,430 组完整配对实验，90 条轨迹，11 张可重建图；无漏/重复结算、额度越限或对账差额。
- M5 Gas 唤醒修复及报告数字方向更正已由 `data/M5/gas_fix_acceptance/final_review.md` 复验通过；它确认的是 M5 第一项问题，不代替组员合规材料或课程最终验收。
- M5 是事件仿真；Gas 由 M2 Py-EVM 回执校准，不能称为 2,430 次真实链上测量。

## 复现命令

从完整项目根目录执行（要求已按 `source_snapshot/requirements.txt` 配置本地环境和 Solidity 编译器）：

```powershell
.venv/Scripts/python.exe -m pytest -q
.venv/Scripts/python.exe -m experiments.run_m5_strategy
.venv/Scripts/python.exe -m experiments.plot_strategy_results
```

包内 `source_snapshot/` 是代码快照；基准和实际输出的权威源仍是原项目仓库，运行命令需在该项目根目录执行。

## 目录说明

`data/M0` 保留历史可复现基线；`data/M1` 至 `data/M4` 保存各阶段机器可读验收输出；`data/M5` 保存正式策略评估及 2026-12-05 的复验记录。烟雾测试被标记在源仓库历史输出中，但不作为正式评估证据。
