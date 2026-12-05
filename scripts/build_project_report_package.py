"""Build a self-contained, report-ready evidence package for FTEC5510 Group 18."""

from __future__ import annotations

from datetime import date
import hashlib
import json
import math
from pathlib import Path
import shutil
import subprocess
import sys
import xml.sax.saxutils as xml

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / 'outputs' / 'project_report_package'
TODAY = date.today().isoformat()
NODE = Path(
    r'C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1204-27-0_26.1204.27.0_x64__3k8sg7r9htsxt\dependencies\node\bin\node.exe'
)
SHARP = Path(
    r'C:\Program Files\WindowsApps\OpenAI.CodexPrimaryRuntime.v26-1204-27-0_26.1204.27.0_x64__3k8sg7r9htsxt\dependencies\node\node_modules\sharp\dist\index.cjs'
)


def read_json(relative: str) -> dict:
    return json.loads((ROOT / relative).read_text(encoding='utf-8'))


def copy_file(relative: str, destination: str) -> None:
    source = ROOT / relative
    if not source.is_file():
        raise FileNotFoundError(source)
    target = OUT / destination
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)


def copy_tree(relative: str, destination: str) -> None:
    source = ROOT / relative
    if not source.is_dir():
        raise FileNotFoundError(source)
    target = OUT / destination
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, target, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def svg_start(width: int, height: int, title: str, subtitle: str = '') -> str:
    heading = f'<text x="48" y="52" class="title">{xml.escape(title)}</text>'
    if subtitle:
        heading += f'<text x="50" y="84" class="subtitle">{xml.escape(subtitle)}</text>'
    return f'''<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">
<defs><marker id="arrow" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="9" markerHeight="9" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#475569"/></marker></defs>
<style>text{{font-family:'Microsoft YaHei','Noto Sans CJK SC',Arial,sans-serif;fill:#172033}}.title{{font-size:30px;font-weight:700}}.subtitle{{font-size:17px;fill:#475569}}.boxTitle{{font-size:20px;font-weight:700}}.body{{font-size:16px}}.small{{font-size:14px;fill:#334155}}.arrowLabel{{font-size:14px;fill:#475569}}.lane{{font-size:18px;font-weight:700;fill:#1e3a8a}}</style>
<rect width="100%" height="100%" fill="#ffffff"/>{heading}'''


def svg_box(x: int, y: int, w: int, h: int, title: str, lines: list[str], *,
            fill: str = '#eff6ff', stroke: str = '#3b82f6', radius: int = 14,
            title_color: str = '#173b73') -> str:
    parts = [f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{radius}" fill="{fill}" stroke="{stroke}" stroke-width="2.5"/>']
    parts.append(f'<text x="{x + 18}" y="{y + 34}" class="boxTitle" fill="{title_color}">{xml.escape(title)}</text>')
    for index, line in enumerate(lines):
        parts.append(f'<text x="{x + 18}" y="{y + 63 + index * 24}" class="body">{xml.escape(line)}</text>')
    return ''.join(parts)


def svg_arrow(x1: int, y1: int, x2: int, y2: int, label: str = '', *,
              dashed: bool = False, bend: int | None = None) -> str:
    dash = ' stroke-dasharray="8 7"' if dashed else ''
    if bend is None:
        path = f'M{x1},{y1} L{x2},{y2}'
        lx, ly = (x1 + x2) // 2, (y1 + y2) // 2 - 10
    else:
        path = f'M{x1},{y1} Q{bend},{y1} {bend},{(y1+y2)//2} T{x2},{y2}'
        lx, ly = bend + 8, (y1 + y2) // 2 - 8
    result = f'<path d="{path}" fill="none" stroke="#475569" stroke-width="3" marker-end="url(#arrow)"{dash}/>'
    if label:
        result += f'<text x="{lx}" y="{ly}" class="arrowLabel">{xml.escape(label)}</text>'
    return result


def write_diagrams() -> None:
    folder = OUT / 'assets' / 'diagrams'
    folder.mkdir(parents=True, exist_ok=True)

    architecture = [svg_start(1600, 940, '系统架构与信任边界', '离线验证原型：SQLite 账本 + 本地 Py-EVM；无真实代币托管')]
    architecture.append('<rect x="350" y="120" width="790" height="665" rx="24" fill="#f8fafc" stroke="#2563eb" stroke-width="3" stroke-dasharray="12 9"/><text x="380" y="155" class="lane">可信网关范围</text>')
    architecture.append(svg_box(55, 180, 245, 140, 'Owner', ['签名授权额度', '撤销授权']))
    architecture.append(svg_box(55, 440, 245, 155, 'AI Agent', ['签名 PaymentIntent', '提交报价 ID 与参数摘要']))
    architecture.append(svg_box(405, 185, 305, 170, 'PolicyGuard / 证据验证', ['校验授权、报价、意图', '接收单与服务商签名回执']))
    architecture.append(svg_box(760, 185, 330, 170, 'SQLite 持久账本', ['原子预留与双层额度', '逐笔证据、状态、审计事件'], fill='#ecfdf5', stroke='#10b981'))
    architecture.append(svg_box(405, 420, 305, 165, 'LSM-Adaptive 调度', ['EWMA、未结算占用率', '动态 Gas 与硬提交期限']))
    architecture.append(svg_box(760, 420, 330, 165, 'M2 清分 / M4 恢复', ['按收款方归集并保留映射', '重启后查询 Provider / 链']))
    architecture.append(svg_box(405, 650, 685, 95, '持久结算窗口', ['固定 window ID、签名交易原文、nonce 与回执']))
    architecture.append(svg_box(1225, 180, 315, 170, 'Provider', ['签名 ServiceQuote', '执行服务并签 ServiceReceipt'], fill='#fff7ed', stroke='#f97316'))
    architecture.append(svg_box(1225, 430, 315, 170, 'SettlementLedger', ['本地 EVM 合约', '限制会话预算与 batch ID 重放'], fill='#f5f3ff', stroke='#8b5cf6'))
    architecture.append(svg_box(1225, 675, 315, 105, 'Payees', ['收到按收款方聚合的金额'], fill='#f0fdf4', stroke='#22c55e'))
    architecture.append(svg_arrow(300, 235, 405, 235, '授权'))
    architecture.append(svg_arrow(300, 500, 405, 295, '签名意图'))
    architecture.append('<path d="M1225,245 L1190,245 L1190,115 L555,115 L555,185" fill="none" stroke="#475569" stroke-width="3" marker-end="url(#arrow)"/><text x="915" y="107" class="arrowLabel">报价 / 签名回执</text>')
    architecture.append(svg_arrow(710, 270, 760, 270))
    architecture.append(svg_arrow(925, 355, 925, 420))
    architecture.append(svg_arrow(710, 500, 760, 500))
    architecture.append(svg_arrow(925, 585, 925, 650))
    architecture.append('<path d="M1090,700 L1175,700 L1175,515 L1225,515" fill="none" stroke="#475569" stroke-width="3" marker-end="url(#arrow)"/><text x="1186" y="625" class="arrowLabel">提交</text>')
    architecture.append(svg_arrow(1380, 600, 1380, 675, '成功结算'))
    architecture.append('<rect x="370" y="815" width="1170" height="78" rx="12" fill="#fff7ed" stroke="#fb923c" stroke-width="2"/><text x="390" y="846" class="small">信任边界：合约只验证 Gateway、会话预算与 batch ID；不验链下签名、records_digest 或服务交付。</text><text x="390" y="872" class="small">模拟余额不是可赎回资产；Gateway 失陷后的语义重复支付，正常路径由 SQLite 每意图唯一窗口约束。</text>')
    architecture.append('</svg>')
    (folder / 'system_architecture.svg').write_text(''.join(architecture), encoding='utf-8')

    lifecycle = [svg_start(1600, 780, '可信支付生命周期', '每一笔付款在链下绑定证据；只有核验成功后进入清分队列')]
    stages = [
        (45, '1. 授权', ['Owner mandate', '签名并设预算']),
        (305, '2. 意图与报价', ['Agent intent +', 'Provider quote']),
        (565, '3. 原子预留', ['验签、比字段、', 'session/admission cap']),
        (825, '4. 接收单与交付', ['Gateway acceptance', 'Provider receipt']),
        (1085, '5. 清分窗口', ['按 payee 聚合', '保留逐笔映射']),
        (1345, '6. 链上结清', ['验证交易/事件', 'Settled'])]
    for x, title, lines in stages:
        lifecycle.append(svg_box(x, 200, 215, 150, title, lines, fill='#eff6ff' if x < 825 else '#ecfdf5', stroke='#3b82f6' if x < 825 else '#10b981'))
    for left in (260, 520, 780, 1040, 1300):
        lifecycle.append(svg_arrow(left, 275, left + 45, 275))
    lifecycle.append(svg_box(470, 485, 315, 125, 'DeliveryUncertain', ['超时 / 无法查询', '保持预留，不推断失败'], fill='#fff7ed', stroke='#f97316'))
    lifecycle.append(svg_box(840, 485, 290, 125, 'Cancelled', ['仅有效签名 FAILED', '释放未结算占用'], fill='#fef2f2', stroke='#ef4444'))
    lifecycle.append('<path d="M875,350 L875,410 L630,410 L630,485" fill="none" stroke="#475569" stroke-width="3" marker-end="url(#arrow)"/><text x="730" y="398" class="arrowLabel">交付不确定</text>')
    lifecycle.append('<path d="M985,350 L985,485" fill="none" stroke="#475569" stroke-width="3" marker-end="url(#arrow)"/><text x="1002" y="430" class="arrowLabel">签名 FAILED</text>')
    lifecycle.append('<text x="520" y="637" class="small">恢复查询到有效 DELIVERED 回执后，重新进入 Payable。</text>')
    lifecycle.append('<text x="75" y="690" class="small">状态主线：Reserved → Payable → Batched → Submitted → Settled；未知交付 / 链上结果始终保留资金占用。</text></svg>')
    (folder / 'payment_lifecycle.svg').write_text(''.join(lifecycle), encoding='utf-8')

    scheduler = [svg_start(1500, 950, 'LSM-Adaptive 调度逻辑', '先执行资金与期限硬约束，再在安全窗口内按目标批量权衡成本与等待')]
    scheduler.append(svg_box(500, 120, 500, 110, '全会话账本快照', ['Payable、EWMA、未结算占用率', 'admission_cap 与 Gas 倍率']))
    scheduler.append(svg_box(500, 285, 500, 95, '存在 Payable？', ['否：保持未决占额，不构造空批次', '是：检查硬约束与安全窗口'], fill='#f8fafc', stroke='#94a3b8'))
    scheduler.append(svg_box(90, 470, 380, 140, '立即提交候选前缀', ['额度压力 ≥ 0.8', '或笔数/金额上限、最早期限'], fill='#fff7ed', stroke='#f97316'))
    scheduler.append(svg_box(560, 470, 380, 140, '安全窗口调节批量', ['M2 Gas × 当前倍率确定目标', 'EWMA 预测可能短缺时提前提交']))
    scheduler.append(svg_box(1030, 470, 380, 140, '达到目标？', ['是：提交候选前缀', '否：等待下一调度事件'], fill='#f5f3ff', stroke='#8b5cf6'))
    scheduler.append(svg_box(90, 730, 380, 110, '建立清分窗口', ['账本重新验签，保存 intent 映射']))
    scheduler.append(svg_box(560, 730, 380, 110, '事件唤醒', ['新 Payable、Gas 倍率变化、最早截止']))
    scheduler.append(svg_box(1030, 730, 380, 110, '目标触发清分窗口', ['签名交易持久化；回执校验后 Settled']))
    scheduler.append(svg_arrow(750, 230, 750, 285))
    scheduler.append('<path d="M610,380 L610,420 L280,420 L280,470" fill="none" stroke="#475569" stroke-width="3" marker-end="url(#arrow)"/><text x="335" y="412" class="arrowLabel">触发硬约束</text>')
    scheduler.append('<path d="M820,380 L820,470" fill="none" stroke="#475569" stroke-width="3" marker-end="url(#arrow)"/><text x="836" y="430" class="arrowLabel">安全窗口</text>')
    scheduler.append(svg_arrow(940, 540, 1030, 540))
    scheduler.append(svg_arrow(280, 610, 280, 730))
    scheduler.append('<path d="M1300,610 L1300,730" fill="none" stroke="#475569" stroke-width="3" marker-end="url(#arrow)"/><text x="1312" y="675" class="arrowLabel">达到</text>')
    scheduler.append('<path d="M1130,610 L1130,675 L750,675 L750,730" fill="none" stroke="#475569" stroke-width="3" marker-end="url(#arrow)"/><text x="920" y="666" class="arrowLabel">未达到</text>')
    scheduler.append('<text x="90" y="895" class="small">Gas 的模拟倍率只改变决策权重，不改变 M2 实测 Gas units；高费用不能越过额度和最晚提交期限。</text></svg>')
    (folder / 'scheduler_logic.svg').write_text(''.join(scheduler), encoding='utf-8')

    recovery = [svg_start(1600, 850, 'Fail-Closed 恢复流程', '恢复使用已持久化的 intent ID、固定 window ID 与签名交易，不靠超时推断失败')]
    recovery.append(svg_box(80, 190, 330, 150, '交付恢复候选', ['DeliveryUncertain；或', '有已签接收单的 Reserved']))
    recovery.append(svg_box(500, 190, 330, 150, '查询 Provider 状态', ['intent_id 查询持久终态', '核对 intent/quote/receipt 绑定']))
    recovery.append(svg_box(1040, 100, 420, 125, '有效 DELIVERED', ['→ Payable，继续占额直到结算'], fill='#ecfdf5', stroke='#10b981'))
    recovery.append(svg_box(1040, 270, 420, 125, '有效 FAILED', ['→ Cancelled，释放占额'], fill='#fef2f2', stroke='#ef4444'))
    recovery.append(svg_box(500, 400, 330, 125, '无终态 / 错误 / 伪造', ['保持原状态和占额', '记录失败，不自动退款'], fill='#fff7ed', stroke='#f97316'))
    recovery.append(svg_box(80, 600, 330, 155, 'Batched / Submitted', ['按固定 window ID 查合约', '交易、calldata 与事件核验']))
    recovery.append(svg_box(500, 600, 330, 155, '链上结果', ['成功且证据匹配 → Settled', '未知 → 保留占额并重播原字节']))
    recovery.append(svg_box(1040, 560, 420, 115, '确认回滚', ['标记 Failed；显式重试才新签交易'], fill='#fef2f2', stroke='#ef4444'))
    recovery.append(svg_box(1040, 700, 420, 115, '预算不变量', ['committed ≤ session_cap', 'outstanding ≤ admission_cap'], fill='#f5f3ff', stroke='#8b5cf6'))
    recovery.append(svg_arrow(410, 265, 500, 265))
    recovery.append(svg_arrow(830, 230, 1040, 160, '成功', bend=900))
    recovery.append(svg_arrow(830, 260, 1040, 330, '终态失败', bend=900))
    recovery.append(svg_arrow(665, 340, 665, 400, '未知'))
    recovery.append(svg_arrow(245, 340, 245, 600, '账本扫描'))
    recovery.append(svg_arrow(410, 680, 500, 680))
    recovery.append(svg_arrow(830, 640, 1040, 620, '已确认回滚', bend=900))
    recovery.append(svg_arrow(830, 710, 1040, 755, '所有未决金额继续占用', bend=900))
    recovery.append('</svg>')
    (folder / 'recovery_flow.svg').write_text(''.join(recovery), encoding='utf-8')

    experiment = [svg_start(1500, 720, 'M5 成对策略实验设计', '共同轨迹控制策略间差异；M5 Gas 为模型估计，不是 2,430 次 EVM 执行')]
    experiment.append(svg_box(60, 210, 300, 190, '90 条外生轨迹', ['稳定 / 稀疏 / 突发', '每类 30 seeds', '每条轨迹 1,000 笔']))
    experiment.append(svg_box(430, 210, 300, 190, '3 类场景', ['基准费用与额度', '动态 Gas 1x/3x/1x', '紧缩 admission_cap=60']))
    experiment.append(svg_box(800, 210, 300, 190, '9 种策略配置', ['逐笔、固定、原 Adaptive', 'Gross-Batch、LSM', '3 项独立消融']))
    experiment.append(svg_box(1170, 210, 270, 190, '2,430 组运行', ['90 × 3 × 9', '每 seed 配对', '每笔对账验收'], fill='#ecfdf5', stroke='#10b981'))
    for left in (360, 730, 1100):
        experiment.append(svg_arrow(left, 305, left + 70, 305))
    experiment.append(svg_box(210, 500, 1080, 120, '输出与统计', ['逐 seed CSV、95% 配对区间、模拟 Gas / 等待 / 完成率 / 额度曲线、11 张可重建 SVG 图']))
    experiment.append(svg_arrow(1305, 400, 1020, 500, bend=1190))
    experiment.append('</svg>')
    (folder / 'm5_experiment_design.svg').write_text(''.join(experiment), encoding='utf-8')


def setup_package() -> None:
    for path in ['data', 'charts', 'assets', 'report', 'source_snapshot',
                 'references', 'compliance', 'tools']:
        (OUT / path).mkdir(parents=True, exist_ok=True)

    copy_tree('outputs/v3_baseline/m0-2026-12-05-final', 'data/M0/baseline')
    copy_file('outputs/v3_m1_summary.json', 'data/M1/v3_m1_summary.json')
    copy_file('outputs/v3_m2/ten_purchase.json', 'data/M2/ten_purchase.json')
    copy_tree('outputs/v3_m2/gas', 'data/M2/gas')
    copy_file('outputs/v3_m3/scheduler_check.json', 'data/M3/scheduler_check.json')
    copy_tree('outputs/v3_m4', 'data/M4')
    for name in ['strategy_runs.csv', 'strategy_summary.json', 'strategy_config.json',
                 'strategy_manifest.json']:
        copy_file(f'outputs/{name}', f'data/M5/{name}')
    copy_tree('outputs/strategy_traces', 'data/M5/strategy_traces')
    copy_tree('outputs/figures', 'charts/M5')
    copy_tree('outputs/v3_m5_gas_fix_acceptance', 'data/M5/gas_fix_acceptance')
    copy_tree('outputs/v3_m5_acceptance_audit_2026-12-05',
              'data/M5/acceptance_audit_2026-12-05')
    copy_tree('outputs/v3_m5_acceptance_2026-12-05',
              'data/M5/acceptance_2026-12-05')
    copy_file('outputs/v3_m2/gas/gas_comparison.svg', 'charts/M2_gas_comparison.svg')

    for name in [
        'v3_创新实施与验收计划.md', 'v3_M0_协议差异与基线.md', 'v3_M0_创新定位草稿.md',
        'v3_M1_可信支付证据链.md', 'v3_M2_清分与Gas验收.md',
        'v3_M3_联合调度验收.md', 'v3_M4_故障恢复与双层预算验收.md',
        'v3_M5_策略对照与三项消融验收.md', 'full_version_contract.md',
        'experiment_protocol.md',
    ]:
        copy_file(f'docs/{name}', f'references/project_docs/{name}')
    copy_file('FTEC5510_Group18_Complete_Project_Plan.pdf',
              'references/course/FTEC5510_Group18_Complete_Project_Plan.pdf')
    copy_file('FTEC5510_Group18_Interim_Task_Assignment.pdf',
              'references/course/FTEC5510_Group18_Interim_Task_Assignment.pdf')

    for folder in ['core', 'contracts', 'services', 'experiments', 'tests', 'scripts']:
        copy_tree(folder, f'source_snapshot/{folder}')
    copy_file('README.md', 'source_snapshot/README.md')
    copy_file('requirements.txt', 'source_snapshot/requirements.txt')

    write_diagrams()

    renderer = f'''const fs = require("fs");
const path = require("path");
const sharp = require({json.dumps(str(SHARP).replace('\\', '/'))});
const root = process.argv[2];
function walk(dir) {{
  return fs.readdirSync(dir, {{withFileTypes:true}}).flatMap(e => e.isDirectory()
    ? walk(path.join(dir,e.name)) : [path.join(dir,e.name)]);
}}
(async () => {{
  for (const src of walk(root).filter(p => p.toLowerCase().endsWith('.svg'))) {{
    const dest = src.slice(0,-4) + '.png';
    await sharp(src, {{density:180}}).resize({{width:2000, withoutEnlargement:true}}).png().toFile(dest);
  }}
}})().catch(e => {{console.error(e); process.exit(1);}});
'''
    (OUT / 'tools' / 'render_svgs.cjs').write_text(renderer, encoding='utf-8')
    if not NODE.exists() or not SHARP.exists():
        raise RuntimeError('Bundled Node.js and sharp are required to render report figures')
    subprocess.run([str(NODE), str(OUT / 'tools' / 'render_svgs.cjs'), str(OUT)], check=True)


def fmt(value: float, digits: int = 2) -> str:
    return f'{value:,.{digits}f}'


def report_elements() -> tuple[list[dict], dict]:
    m1 = read_json('outputs/v3_m1_summary.json')
    m2 = read_json('outputs/v3_m2/ten_purchase.json')
    gas = read_json('outputs/v3_m2/gas/gas_comparison.json')
    m3 = read_json('outputs/v3_m3/scheduler_check.json')
    m4 = read_json('outputs/v3_m4/summary.json')
    m5 = read_json('outputs/strategy_summary.json')
    manifest = read_json('outputs/strategy_manifest.json')
    scenarios = m5['scenarios']

    def metric(scenario: str, policy: str, name: str, field: str = 'mean') -> float:
        return float(scenarios[scenario]['policies'][policy]['metrics'][name][field])

    def paired(scenario: str, policy: str, name: str) -> dict:
        return scenarios[scenario]['policies'][policy]['paired_difference_vs_lsm_adaptive'][name]

    gas_table = []
    for n, payees in [(10, 2), (10, 10), (50, 2), (50, 10)]:
        case = next(c for c in gas['cases'] if c['size'] == n and c['payee_count'] == payees)
        individual = case['modes']['individual']['settlement_gas_total']
        gross = case['modes']['gross_batch']['settlement_gas_total']
        netted = case['modes']['payee_aggregated']['settlement_gas_total']
        gas_table.append([
            f'{n} / {payees}', f'{individual:,}', f'{gross:,}', f'{netted:,}',
            f'{100*(individual-netted)/individual:.2f}%',
            f'{100*(gross-netted)/gross:.2f}%'
        ])

    base_rows = []
    for regime, label in [('steady', '稳定'), ('sparse', '稀疏'), ('bursty', '突发')]:
        base_rows.append([
            label,
            fmt(metric(regime, 'lsm_adaptive', 'settlement_transaction_count')),
            fmt(metric(regime, 'lsm_adaptive', 'simulated_gas_per_purchase'), 1),
            f"{metric(regime, 'lsm_adaptive', 'p50_settlement_wait_seconds'):.2f} / {metric(regime, 'lsm_adaptive', 'p95_settlement_wait_seconds'):.2f}",
            f"{metric(regime, 'lsm_adaptive', 'completed_rate')*100:.1f}% / {metric(regime, 'lsm_adaptive', 'rejected_rate')*100:.1f}%"
        ])

    aggregation_rows = []
    for regime, label in [('steady', '稳定'), ('sparse', '稀疏'), ('bursty', '突发')]:
        delta = paired(regime, 'gross_batch', 'simulated_gas_per_purchase')
        gross_mean = metric(regime, 'gross_batch', 'simulated_gas_per_purchase')
        full_mean = metric(regime, 'lsm_adaptive', 'simulated_gas_per_purchase')
        aggregation_rows.append([
            label, fmt(delta['mean'], 2),
            f"{fmt(delta['ci95_low'], 2)} 至 {fmt(delta['ci95_high'], 2)}",
            f'{100*(gross_mean-full_mean)/gross_mean:.2f}%'
        ])

    ablation_rows = []
    for scenario, label in [('steady_tight_cap', '稳定，cap=60'),
                            ('bursty_tight_cap', '突发，cap=60')]:
        lsm = metric(scenario, 'lsm_adaptive', 'completed_rate') * 100
        no_liq = metric(scenario, 'lsm_no_liquidity', 'completed_rate') * 100
        delta = paired(scenario, 'lsm_no_liquidity', 'completed_rate')
        ablation_rows.append([
            label, f'{lsm:.2f}%', f'{no_liq:.2f}%',
            f'{100*delta["mean"]:.2f} pp '
            f'({100*delta["ci95_low"]:.2f} 至 {100*delta["ci95_high"]:.2f})'
        ])
    for regime, label in [('steady', '稳定'), ('sparse', '稀疏'), ('bursty', '突发')]:
        delta = paired(regime, 'lsm_no_prediction', 'p95_settlement_wait_seconds')
        ablation_rows.append([
            f'{label}，关闭 EWMA',
            f"{metric(regime, 'lsm_adaptive', 'p95_settlement_wait_seconds'):.2f} s",
            f"{metric(regime, 'lsm_no_prediction', 'p95_settlement_wait_seconds'):.2f} s",
            f'+{delta["mean"]:.3f} s '
            f'({delta["ci95_low"]:.3f} 至 {delta["ci95_high"]:.3f})'
        ])

    fee_delta_stable = paired('steady_dynamic_gas', 'lsm_no_gas', 'simulated_fee_index')
    fee_delta_bursty = paired('bursty_dynamic_gas', 'lsm_no_gas', 'simulated_fee_index')
    # Stored differences are ablation minus full LSM; report the requested full-minus-ablation direction.
    stable_full_minus_no_gas = {
        'mean': -fee_delta_stable['mean'],
        'low': -fee_delta_stable['ci95_high'],
        'high': -fee_delta_stable['ci95_low'],
    }
    bursty_full_minus_no_gas = {
        'mean': -fee_delta_bursty['mean'],
        'low': -fee_delta_bursty['ci95_high'],
        'high': -fee_delta_bursty['ci95_low'],
    }

    elements: list[dict] = []

    def h(level: int, text: str) -> None:
        elements.append({'type': 'heading', 'level': level, 'text': text})

    def p(text: str) -> None:
        elements.append({'type': 'paragraph', 'text': text})

    def bullets(items: list[str]) -> None:
        elements.append({'type': 'bullets', 'items': items})

    def table(headers: list[str], rows: list[list[str]]) -> None:
        elements.append({'type': 'table', 'headers': headers, 'rows': rows})

    def figure(key: str, caption: str) -> None:
        elements.append({'type': 'figure', 'key': key, 'caption': caption})

    h(1, '1. 项目目标与研究贡献')
    p('本项目研究受限授权下的 AI Agent 如何购买高频、低额的数字服务，并在服务交付、账本记账与链上结算之间保持可验证的证据和资金守恒。系统以 Data 与 Compute 两类模拟服务为例，搭建 Owner 授权、Agent 意图、Provider 报价/回执、Gateway 账本、按收款方清分、动态调度及故障恢复的端到端原型。')
    p('研究问题有三项：第一，签名报价、绑定意图的接收单和签名交付回执能否作为应付款的必要依据；第二，按收款方归集是否能在收款方数小于采购笔数时减少本地 EVM Gas；第三，在硬预算、提交期限和不同费用/到达负载下，事件驱动的 LSM-Adaptive 如何权衡结算成本、等待和完成率。')
    p('项目贡献是特定约束下的系统组合和可复现实证：可信证据进入 Payable 的链下规则、同收款方聚合与逐笔映射、以 EWMA/未结算额度/费用倍率联合调度，以及未知状态 fail-closed 恢复。它不主张发明签名授权、HTTP 402 或批量结算；对外部 AP2/x402 方案的边界以项目定位材料为准。')

    h(1, '2. 系统架构、角色与信任边界')
    figure('assets/diagrams/system_architecture.png', '图 1. 系统组件与信任边界。Gateway 负责链下证据和逐笔账本；本地合约执行会话级额度与 batch ID 防重放。')
    table(['角色/组件', '职责', '信任边界'], [
        ['Owner / Agent', 'Owner 签发有额度和端点范围的 mandate；Agent 对具体意图签名。', 'Agent 无权改写 Owner 预算或以自报身份替代可信签名。'],
        ['Provider', '签名报价，执行数字服务并返回绑定请求的终态回执。', '只有可信 Provider 的有效 DELIVERED 回执可形成 Payable。'],
        ['Gateway / SQLite', '验签、原子预留、保留逐笔证据、清分、调度和恢复。', '正常路径依赖 Gateway 可信；SQLite 逐意图唯一窗口约束语义重复入账。'],
        ['SettlementLedger / Py-EVM', '按 payee/amount 记账，约束预存会话预算和同 batch ID 重放。', '合约不验链下签名、records_digest 或服务是否交付；测试余额非真实资产。'],
    ])

    h(1, '3. 支付、清分与恢复机制')
    figure('assets/diagrams/payment_lifecycle.png', '图 2. 可信支付生命周期及 fail-closed 分支。')
    p('M1 将服务报价、Agent 意图、GatewayAcceptance 和 Provider ServiceReceipt 持久化并相互绑定。M1 的五笔样例为 3 笔 Data（共 6 单位）和 2 笔 Compute（共 30 单位）；从 50 单位会话额度结算 36，剩余 14，数据库、Owner 扣款、Provider 入账和链上事件对账差额为 0。')
    p('M2 从账本重新核验成功回执，再建立稳定排序的结算窗口、收款方聚合项和 intent 到子批次/事件的映射。这里是单向付款的同收款方归集，不存在 A 欠 B 与 B 欠 A 的相互抵销，因此报告使用 payee aggregation / clearing，避免把它说成严格双边债务轧差。十笔样例含 7 笔 Data 与 3 笔 Compute，合计 59；链上收款项为 14 与 45，账本、Owner 扣款、会话花费和 Provider 入账差额为 0。')
    figure('charts/M2_gas_comparison.png', '图 3. M2 本地 Py-EVM 成功结算 Gas 对比。部署、充值和会话创建成本单列，不计入表中结算 Gas。')
    table(['采购数 / 收款方数', '逐笔总 Gas', '未聚合 Gross', '按收款方聚合', '相对逐笔节省', '相对 Gross 节省'], gas_table)
    p('收益取决于收款方集中度。50 笔、2 个收款方的聚合结果相对逐笔减少 96.55%，相对 Gross 减少 61.55%；10 笔、10 个收款方时聚合与 Gross 都为 340,315 Gas，说明收款方数接近采购数时归集收益消失。以上是相同合约、工作负载和本地 Py-EVM 下的实测值，不代表公共链费用。')

    h(1, '4. 联合调度与故障恢复')
    figure('assets/diagrams/scheduler_logic.png', '图 4. LSM-Adaptive 决策次序和事件唤醒。')
    p('LSM 对单个会话的最老 Payable 前缀决策。流动性占用达到 admission_cap 的 80%、笔数/金额硬上限或最早提交期限时优先提交；其余安全窗口中按 M2 Gas 校准与费用倍率调整目标批量，并用 EWMA 估计到达率。预测只影响提前提交，不可延后硬期限。Gas 倍率变化与新 Payable、最早截止一样会唤醒策略；动态实验在轨迹跨度的 25% 和 75% 切换时复评。')
    p('M3 确定性场景在三倍费用下让前九笔等待，第十笔使占用达到 59/60 后触发提交；同一窗口归集两项收款，结算 59，差额为 0。M5 的三个消融分别关闭 EWMA 预测、额度压力响应和 Gas 响应；关闭额度响应不会关闭 SQLite 原子 admission_cap，关闭 Gas 响应把策略有效倍率固定为 1。')
    figure('assets/diagrams/recovery_flow.png', '图 5. 交付与链上结算的恢复分支。')
    p('M4 恢复扫描 DeliveryUncertain，以及带有已持久化 Gateway acceptance 的 Reserved 付款；没有接收单的 Reserved 不视作已发送服务请求。有效签名 DELIVERED 进入 Payable，明确 FAILED 才进入 Cancelled；无终态、HTTP 错误或伪造证据保留原状态与占用。Batched/Submitted 根据固定 window ID、交易 calldata 和链上事件核验；不确定时保留占用并重播同一已签交易。六类故障注入、Reserved 崩溃窗口回归和并发额度检查均有原始案例记录。')
    p('预算不变量为：committed = Reserved + DeliveryUncertain + Payable + Batched + Submitted + Settled；outstanding = Reserved + DeliveryUncertain + Payable + Batched + Submitted；committed ≤ session_cap，outstanding ≤ admission_cap ≤ session_cap。Settled 继续消耗会话预算，但不再占用未决额度；Cancelled 不消耗预算。')

    h(1, '5. 实现阶段与验收证据')
    stage_rows = [
        ['M0 基线', '冻结可复现环境、代码与历史证据；确认原有流程 5 笔、结算 36/预算 50、对账 0。', '基线 manifest、源码快照、interim_summary、gas_benchmark。'],
        ['M1 可信支付证据', f"{m1['evidence_count']} 份签名证据；结算 {m1['settled_db']}、余额 {m1['remaining_budget']}、差额 {m1['reconciliation_diff']}。", 'v3_m1_summary.json 与 M1 测试。'],
        ['M2 聚合清分与 Gas', f"十笔清分总额 {m2['window']['total_amount']}；链上聚合项 {len(m2['window']['groups'])}；差额 {m2['reconciliation_diff']}。", 'ten_purchase.json、Gas 12 组回执、可重算 SVG。'],
        ['M3 联合调度', f"十次 tick；最终因流动性压力提交 {m3['ticks'][-1]['actual_count']} 笔，三倍费用样例对账 {m3['reconciliation_diff']}。", 'scheduler_check.json、决策快照和本地链回执。'],
        ['M4 故障恢复', f"六个固定案例通过：{m4['six_cases_passed']}；Reserved 崩溃回归通过：{m4['reserved_crash_regressions_passed']}；未知 2 单位继续占额。", 'summary.json、F-01–F-06、Reserved 崩溃案例、faults.xml。'],
        ['M5 策略实验', f"{manifest['rows_written']:,} 组；{manifest['trace_files_written']} 条轨迹；{manifest['figure_count']} 张图；动态 Gas 第一项最终复验已通过。", '逐 seed CSV、配置、统计汇总、轨迹、正式验收和复验记录。'],
    ]
    table(['阶段', '实现与结果', '主要证据'], stage_rows)
    p('当前工作区全量测试记录为 101 项通过。M5 Gas 唤醒修复、450 组独立重放及突发动态 Gas 文档数字更正已在所附 final_review.md 中复验通过。该结论是 M5 第一项问题关闭的证据，不等同于课程报告的组员反思、学术诚信签名、VeriGuide 或教师最终验收。')

    h(1, '6. M5 策略评估与主要结论')
    figure('assets/diagrams/m5_experiment_design.png', '图 6. 成对实验结构：90 条外生轨迹跨场景与策略复用。')
    p(f"M5 以稳定（2 请求/秒）、稀疏（0.15 请求/秒）和突发（20 秒 5/秒、40 秒 0.1/秒）三类到达过程生成 30 个配对 seed，每条 1,000 笔。每条轨迹在基准、动态 Gas（1x/3x/1x）和紧缩额度（admission_cap=60）三场景下，由九种策略共用，因此是 90 条唯一轨迹、2,430 组策略级运行。所有服务交付成功，拒单仅由准入等待 15 秒超时产生。")
    table(['基准负载', 'LSM 结算交易数均值', '模拟 Gas / 生成笔', 'P50 / P95 等待（秒）', '完成 / 拒单率'], base_rows)
    figure('charts/M5/simulated_gas_per_purchase.png', '图 7. M5 各策略模拟 Gas/请求；费用模型由 M2 回执插值/外推，非 M5 链上实测。')
    table(['负载', 'Gross 相对 LSM 减少 Gas/笔', '成对 95% 区间', '相对 Gross 节省'], aggregation_rows)
    p('在完全相同的 LSM 提交时点下，按收款方聚合降低稳定和突发负载的模拟 Gas/笔约 19.45% 与 17.25%；稀疏负载仅约 0.56%，因为很多窗口很小。M5 结果说明聚合收益受负载、收款方数量和批次大小影响，不支持宣称对所有场景都有显著收益。')
    figure('charts/M5/p95_settlement_wait_seconds.png', '图 8. 结算等待 P95：调度成本改善伴随可见的等待差异。')
    table(['消融对比', '完整 LSM', '关闭组件', '配对差与 95% 区间'], ablation_rows)
    figure('charts/M5/simulated_fee_index.png', '图 9. 动态费用指数；指数为模拟 Gas × 注入倍率，非法币或代币成本。')
    p(f"动态 Gas 稳定场景中，完整方案减关闭 Gas 响应的费用指数差为 {stable_full_minus_no_gas['mean']/1e6:+.2f} 百万（95% CI {stable_full_minus_no_gas['low']/1e6:+.2f} 至 {stable_full_minus_no_gas['high']/1e6:+.2f} 百万），P95 等待从基准 7.27 秒增至 10.99 秒。突发场景差为 {bursty_full_minus_no_gas['mean']/1e6:+.2f} 百万（95% CI {bursty_full_minus_no_gas['low']/1e6:+.2f} 至 {bursty_full_minus_no_gas['high']/1e6:+.2f} 百万），区间跨零，不能判断完整方案稳定降低费用。")
    p('最终自动验收显示：所有 2,430 行使用正确配对轨迹；请求均为 Settled 或 Rejected；无重复/漏结算；峰值未决额不超过 admission_cap；已结算金额与 Provider 入账对账差额为 0；11 张 SVG 可从 CSV 重建。')

    h(1, '7. 监管映射、限制与下一步')
    table(['主题', '与原型的关系', '限制与报告表述'], [
        ['预存额度与流动性（PFMI 4/7 的概念映射）', 'Owner 预存余额、SQLite 原子预留、admission_cap 和会话预算约束未决风险。', '原型不等于合规资金安排或持牌支付服务，不据此作合规认证。'],
        ['结算最终性（PFMI 8）', '区分 Payable、Submitted、Settled；只在验证链上回执后结束未决状态。', '本地 Py-EVM 重建对象不测试公共链最终性、重组深度或外部 RPC 故障。'],
        ['操作风险（PFMI 17）', 'SQLite 持久化、幂等恢复、六类故障注入及恢复事件日志。', '没有 24/7 生产运维、灾备机房或真实第三方服务可用性测试。'],
        ['香港监管 / Agent 责任', '可将 mandate、可信签名人与交易审计作为未来 KYA/AML 控制的基础。', '未实现客户身份核验、制裁筛查、AML 监控或真实法币/代币收付；具体牌照分类须由实际资金和业务模型另行判断。'],
    ])
    p('主要工程限制包括：合约不会验证链下报价/回执或意图摘要；获授权但失陷的 Gateway 可换用新 batch ID 重复表达同一语义义务，正常 Gateway 路径靠 SQLite 唯一约束阻止；M5 固定两个收款方、所有交付成功、不建模 Provider 服务时间、网络拥堵或链重组；Gas 倍率为人为注入，模拟结果不可替代完整负载的 EVM 或公共网络实测。')
    p('下一步应完成真实组员信息、个人反思、AI 使用说明和诚信声明；由全组复核参考文献与监管来源；把报告中的阶段状态与最新验收意见逐条对齐；根据教师要求追加 VeriGuide/签名材料。演示与 slides 不在本资料包范围内。')

    h(1, '参考资料与证据索引')
    bullets([
        '[1] FTEC5510 Group 18, Complete Project Plan, v3.0, 2026-12-05；报告页数、章节和合规附件要求见 Chapter 8.2。',
        '[2] 项目内部验收资料：v3_M0 至 v3_M5 文档、full_version_contract.md、experiment_protocol.md，均随包保存。',
        '[3] AP2 官方概览：https://github.com/google-agentic-commerce/AP2/blob/main/docs/overview.md。项目只引用其授权/意图背景，不宣称兼容实现。',
        '[4] x402 Foundation EVM batch-settlement 规范：https://github.com/x402-foundation/x402/blob/main/specs/schemes/batch-settlement/scheme_batch_settlement_evm.md。',
        '[5] BIS / CPSS-IOSCO, Principles for Financial Market Infrastructures (2012): https://www.bis.org/cpmi/publ/d101a.pdf。本文 PFMI 仅为概念映射。',
        '[6] 香港监管与 Project Ensemble 背景来源及官方资料链接以课程项目计划 PDF 第 6、8 章为准；提交前应核验正式网页版本和页码。',
    ])

    meta = {
        'm1': m1, 'm2': m2, 'm3': m3, 'm4': m4, 'manifest': manifest,
        'base_rows': base_rows, 'gas_table': gas_table,
        'aggregation_rows': aggregation_rows, 'ablation_rows': ablation_rows,
        'stable_fee_delta': stable_full_minus_no_gas,
        'bursty_fee_delta': bursty_full_minus_no_gas,
    }
    return elements, meta


def write_markdown(elements: list[dict]) -> None:
    lines = [
        '# 面向 AI Agent 数字服务交易的微支付基础设施设计与评估',
        '',
        'FTEC5510 Advanced Financial Infrastructure · Group 18',
        '',
        f'资料包日期：{TODAY}  ',
        '组员姓名与学号：待全组填写',
        '',
        '## Executive Summary',
        '',
        '本项目构建受限授权下的 AI Agent 微支付原型，将签名授权与意图、Provider 报价/交付回执、SQLite 原子预留、同收款方清分、本地 Py-EVM 结算及崩溃恢复连成可验证的证据链。M2 十笔案例按 14/45 两项聚合、结算 59，差额为 0；同一工作负载下的 10 笔/2 收款方清分 Gas 从逐笔 793,606、Gross 165,127 降至 130,347。M5 以 90 条共享轨迹比较九种策略，完成 2,430 组运行；结果显示聚合收益依赖收款方集中度，额度感知改善紧缩额度下的完成率，而预测和费用响应带来等待/成本权衡。实验、代码和局限均按来源归档。系统使用本地模拟余额而非真实资产；M5 Gas 为基于 M2 Py-EVM 回执的仿真估算。',
        '',
        '## 目录',
        '',
        '1. 项目目标与研究贡献  ',
        '2. 系统架构、角色与信任边界  ',
        '3. 支付、清分与恢复机制  ',
        '4. 联合调度与故障恢复  ',
        '5. 实现阶段与验收证据  ',
        '6. M5 策略评估与主要结论  ',
        '7. 监管映射、限制与下一步  ',
        '参考资料与证据索引',
        '',
        '---',
        '',
    ]
    for element in elements:
        kind = element['type']
        if kind == 'heading':
            lines.extend(['#' * (element['level'] + 1) + ' ' + element['text'], ''])
        elif kind == 'paragraph':
            lines.extend([element['text'], ''])
        elif kind == 'bullets':
            lines.extend([f'- {item}' for item in element['items']])
            lines.append('')
        elif kind == 'table':
            headers = element['headers']
            lines.append('| ' + ' | '.join(headers) + ' |')
            lines.append('| ' + ' | '.join(['---'] * len(headers)) + ' |')
            lines.extend('| ' + ' | '.join(str(c).replace('|', '/') for c in row) + ' |' for row in element['rows'])
            lines.append('')
        elif kind == 'figure':
            lines.extend([f'![{element["caption"]}](../{element["key"]})', '', f'*{element["caption"]}*', ''])
    (OUT / 'report' / 'FTEC5510_Project_Report_Source.md').write_text('\n'.join(lines), encoding='utf-8')


def set_cell_shading(cell, fill: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement('w:shd')
    shd.set(qn('w:fill'), fill)
    tc_pr.append(shd)


def set_repeat_table_header(row) -> None:
    tr_pr = row._tr.get_or_add_trPr()
    tbl_header = OxmlElement('w:tblHeader')
    tbl_header.set(qn('w:val'), 'true')
    tr_pr.append(tbl_header)


def add_page_field(paragraph) -> None:
    field = OxmlElement('w:fldSimple')
    field.set(qn('w:instr'), 'PAGE')
    paragraph._p.append(field)


def configure_styles(doc: Document) -> None:
    section = doc.sections[0]
    section.page_width = Inches(8.5)
    section.page_height = Inches(11)
    section.top_margin = Inches(0.65)
    section.bottom_margin = Inches(0.65)
    section.left_margin = Inches(0.7)
    section.right_margin = Inches(0.7)
    for style_name, size, bold, color in [
        ('Normal', 10.5, False, '202938'),
        ('Title', 22, True, '173B73'),
        ('Heading 1', 15, True, '173B73'),
        ('Heading 2', 12.5, True, '245A8D'),
        ('Heading 3', 11, True, '245A8D'),
    ]:
        style = doc.styles[style_name]
        style.font.name = 'Times New Roman'
        style.font.size = Pt(size)
        style.font.bold = bold
        style.font.color.rgb = RGBColor.from_string(color)
        style._element.rPr.rFonts.set(qn('w:eastAsia'), 'Microsoft YaHei')
        if style_name == 'Normal':
            style.paragraph_format.line_spacing = 1.08
            style.paragraph_format.space_after = Pt(5)
        else:
            style.paragraph_format.space_before = Pt(8)
            style.paragraph_format.space_after = Pt(5)
            style.paragraph_format.keep_with_next = True
    title_style = doc.styles['Title']
    for border in title_style.element.xpath('./w:pPr/w:pBdr/w:bottom'):
        border.set(qn('w:val'), 'nil')
    footer = section.footer.paragraphs[0]
    footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = footer.add_run('FTEC5510, Group 18, ')
    run.font.size = Pt(8)
    run.font.name = 'Times New Roman'
    add_page_field(footer)


def add_report_table(doc: Document, headers: list[str], rows: list[list[str]]) -> None:
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = 'Table Grid'
    table.autofit = True
    header = table.rows[0]
    set_repeat_table_header(header)
    for idx, text in enumerate(headers):
        cell = header.cells[idx]
        cell.text = text
        set_cell_shading(cell, '244A73')
        cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        for run in cell.paragraphs[0].runs:
            run.font.bold = True
            run.font.color.rgb = RGBColor(255, 255, 255)
            run.font.size = Pt(8.5)
            run.font.name = 'Times New Roman'
            run._element.rPr.rFonts.set(qn('w:eastAsia'), 'Microsoft YaHei')
    for row_index, values in enumerate(rows):
        cells = table.add_row().cells
        for idx, value in enumerate(values):
            cells[idx].text = str(value)
            cells[idx].vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            if row_index % 2:
                set_cell_shading(cells[idx], 'F3F6FA')
            for paragraph in cells[idx].paragraphs:
                paragraph.paragraph_format.space_after = Pt(1)
                paragraph.paragraph_format.line_spacing = 1.0
                for run in paragraph.runs:
                    run.font.size = Pt(8.2)
                    run.font.name = 'Times New Roman'
                    run._element.rPr.rFonts.set(qn('w:eastAsia'), 'Microsoft YaHei')
    doc.add_paragraph().paragraph_format.space_after = Pt(1)


def build_docx(elements: list[dict]) -> Path:
    doc = Document()
    configure_styles(doc)
    doc.core_properties.title = '面向 AI Agent 数字服务交易的微支付基础设施设计与评估'
    doc.core_properties.subject = 'FTEC5510 Group 18 技术项目报告草稿与复现证据索引'
    doc.core_properties.author = 'FTEC5510 Group 18'
    doc.core_properties.keywords = 'AI Agent, micropayment, SQLite, Py-EVM, settlement, recovery'

    title = doc.add_paragraph(style='Title')
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title.paragraph_format.space_before = Pt(120)
    title.add_run('面向 AI Agent 数字服务交易的\n微支付基础设施设计与评估')
    subtitle = doc.add_paragraph()
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER
    subtitle.paragraph_format.space_before = Pt(24)
    run = subtitle.add_run('FTEC5510 Advanced Financial Infrastructure · Group 18')
    run.bold = True
    run.font.size = Pt(13)
    doc.add_paragraph()
    for line in [f'报告资料包版本：{TODAY}', '组员姓名与学号：待全组填写', '报告状态：技术报告草稿，须补齐组员与合规材料']:
        para = doc.add_paragraph()
        para.alignment = WD_ALIGN_PARAGRAPH.CENTER
        para.add_run(line)
    doc.add_page_break()

    doc.add_heading('Executive Summary', level=1)
    summary = ('本项目构建受限授权下的 AI Agent 微支付原型，将签名授权与意图、Provider 报价/交付回执、SQLite 原子预留、同收款方清分、本地 Py-EVM 结算及崩溃恢复连成可验证的证据链。M2 十笔案例按 14/45 两项聚合、结算 59，差额为 0；同一工作负载下的 10 笔/2 收款方清分 Gas 从逐笔 793,606、Gross 165,127 降至 130,347。M5 以 90 条共享轨迹比较九种策略，完成 2,430 组运行；结果显示聚合收益依赖收款方集中度，额度感知改善紧缩额度下的完成率，而预测和费用响应带来等待/成本权衡。实验、代码和局限均按来源归档。系统使用本地模拟余额而非真实资产；M5 Gas 为基于 M2 Py-EVM 回执的仿真估算。')
    doc.add_paragraph(summary)
    doc.add_heading('目录', level=1)
    for item in ['1. 项目目标与研究贡献', '2. 系统架构、角色与信任边界',
                 '3. 支付、清分与恢复机制', '4. 联合调度与故障恢复',
                 '5. 实现阶段与验收证据', '6. M5 策略评估与主要结论',
                 '7. 监管映射、限制与下一步', '参考资料与证据索引']:
        doc.add_paragraph(item, style='List Number')
    doc.add_page_break()

    for element in elements:
        kind = element['type']
        if kind == 'heading':
            doc.add_heading(element['text'], level=element['level'])
        elif kind == 'paragraph':
            para = doc.add_paragraph(element['text'])
            para.paragraph_format.widow_control = True
        elif kind == 'bullets':
            for item in element['items']:
                doc.add_paragraph(item, style='List Bullet')
        elif kind == 'table':
            add_report_table(doc, element['headers'], element['rows'])
        elif kind == 'figure':
            image_path = OUT / element['key']
            if not image_path.is_file():
                raise FileNotFoundError(image_path)
            with Image.open(image_path) as image:
                ratio = image.height / image.width
            width = 6.85
            height = width * ratio
            if height > 4.65:
                width = 4.65 / ratio
            para = doc.add_paragraph()
            para.alignment = WD_ALIGN_PARAGRAPH.CENTER
            para.paragraph_format.space_after = Pt(1)
            para.add_run().add_picture(str(image_path), width=Inches(width))
            caption = doc.add_paragraph()
            caption.alignment = WD_ALIGN_PARAGRAPH.CENTER
            caption.paragraph_format.space_after = Pt(6)
            run = caption.add_run(element['caption'])
            run.italic = True
            run.font.size = Pt(8.5)
            run.font.color.rgb = RGBColor(75, 85, 99)
    path = OUT / 'report' / 'FTEC5510_Project_Report.docx'
    doc.save(path)
    return path


def write_compliance(meta: dict) -> None:
    (OUT / 'compliance' / 'submission_checklist.md').write_text('''# 提交前合规清单

本资料包整理了技术报告和可追溯证据。下列项目需要全组成员补充或正式核验，不能由项目代码数据替代。

- [ ] 在封面填写全体成员姓名、学号及实际贡献。
- [ ] 每位成员独立撰写个人反思，按课程要求填写字数并确认本人观点。
- [ ] 全组核对参考文献的正式网页、题名、发布日期和访问日期；尤其核对香港监管及 Project Ensemble 引文。
- [ ] 完成课程要求的 Academic Honesty Declaration，并由全体成员签名。
- [ ] 按学校/课程规定提交 VeriGuide 或其他原创性报告。
- [ ] 核对报告正文页数不超过课程限制，并按最终模板更新目录、页码、图表编号。
- [ ] 确认 M5 其余所有验收项及教师最终要求；随包 final_review.md 只确认 M5 Gas 唤醒第一项及其文档数字修正。
- [ ] 由全组复核报告的技术主张、监管表述和证据引用后定稿。

演示和 slides 不包含在本资料包中。
''', encoding='utf-8')
    (OUT / 'compliance' / 'individual_reflection_template.md').write_text('''# Individual Reflection Template

Member name: [fill in]  
Student ID: [fill in]  
Contribution area: [fill in]

Write an individually authored reflection addressing planning, design choices, evaluation, limitations, and what you learned. Follow the course word limit and do not copy another member's reflection.
''', encoding='utf-8')
    (OUT / 'compliance' / 'ai_use_acknowledgement.md').write_text('''# AI Use Acknowledgement Draft

This project used OpenAI Codex as an AI assistant for code implementation and debugging, review of development evidence, and preparation of the report materials in this package. The tool generated or edited code and report prose during development. Group members must review the final text and source, describe any additional AI tools they used, and amend this acknowledgement to match the course's required format before submission. This draft does not claim that a human member reviewed or approved material unless the group confirms it.
''', encoding='utf-8')
    (OUT / 'compliance' / 'academic_honesty_declaration_template.md').write_text('''# Academic Honesty Declaration Template

Insert the exact declaration required by the course or university. List every group member's name and student ID, and obtain every required signature. Do not treat this template as a signed declaration.
''', encoding='utf-8')


def write_readme(meta: dict) -> None:
    manifest = meta['manifest']
    text = f'''# FTEC5510 Group 18 Project Report Package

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
- M5：{manifest['rows_written']:,} 组完整配对实验，{manifest['trace_files_written']} 条轨迹，{manifest['figure_count']} 张可重建图；无漏/重复结算、额度越限或对账差额。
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
'''
    (OUT / 'README.md').write_text(text, encoding='utf-8')


def write_manifest() -> None:
    entries = []
    for path in sorted(p for p in OUT.rglob('*') if p.is_file() and p.name != 'package_manifest.json'):
        entries.append({
            'path': path.relative_to(OUT).as_posix(),
            'size_bytes': path.stat().st_size,
            'sha256': sha256(path),
        })
    source_refs = {}
    for rel in ['README.md', 'core/scheduler.py', 'core/ledger_db.py',
                'core/recovery.py', 'contracts/SettlementLedger.sol',
                'experiments/m5_strategy.py', 'experiments/run_m5_strategy.py',
                'outputs/strategy_runs.csv', 'outputs/strategy_summary.json',
                'outputs/strategy_manifest.json']:
        p = ROOT / rel
        if p.is_file():
            source_refs[rel] = sha256(p)
    payload = {
        'package': 'FTEC5510 Group 18 Project Report Package',
        'generated_on': TODAY,
        'source_repository_root': str(ROOT),
        'source_git_head': subprocess.run(
            ['git', 'rev-parse', 'HEAD'], cwd=ROOT, check=True,
            capture_output=True, text=True
        ).stdout.strip(),
        'report_status': 'technical report draft; group compliance fields require completion',
        'source_files_sha256': source_refs,
        'files': entries,
    }
    (OUT / 'package_manifest.json').write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding='utf-8')


def main() -> None:
    setup_package()
    elements, meta = report_elements()
    write_markdown(elements)
    build_docx(elements)
    write_compliance(meta)
    write_readme(meta)
    write_manifest()
    print(f'Built project report package at {OUT}')
    print(f"M5 rows={meta['manifest']['rows_written']}; figures={meta['manifest']['figure_count']}; traces={meta['manifest']['trace_files_written']}")


if __name__ == '__main__':
    main()
