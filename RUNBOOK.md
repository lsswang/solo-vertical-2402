# 亚式期权重估与对冲费用核销办单手册

本目录用一个无第三方依赖的 Python 3.11 程序，把题述场景落成可重放、可回查的事件流：

- 亚式价值：`V(t)=max(mean(当前有效定盘/远期报价)-K, 0)`，两段等权，贴现因子固定为 1。
- 固定值按 `publish / withdraw / correct` 和到达顺序维护；更正不删除原参考价。
- 远期报价有独立更新序列；时点重估只使用费用登记时刻前已到达的事件。
- 每一步保留 before/after 快照、精确损益差、直接价格效应和行权价下限交互项。
- 费用台校验：幂等键/成交号、授权委托是否分给本票、成交是否真实且数量不超授权、
  成交与正向重估更新是否落在实际委托窗口、费用是否超过日内额度。
- 通过则写 `posted` 费用登记和会计分录；不通过则写 `pending_review`，不写分录、不占额度。
- 重复回调按 `idempotency_key` 或 `fill_id` 幂等返回。

## 一键复跑

```bash
cd /workspace
./scripts/run_demo.sh
```

该脚本会先运行 8 个 unittest，然后执行 `scenarios/` 下全部 5 个场景，
并打印主批重估链、主批费用账和外部成交自定义场景摘要。

也可以只跑测试：

```bash
python3 -m unittest discover -s tests -v
```

## 本次选择的认账方式

选择题目允许的第一种：**按当时可见更新逐笔认账，日终再用完整事件链审计**。

理由是主批在 `10:00` 远期上调时已经同时具备：

1. 当时可见的重估增量；
2. 分配给本票的真实套保委托；
3. 经纪人真实成交、数量和费用；
4. 成交与更新都在合规委托窗口内；
5. 一元费用不超过一元日内额度。

因此该费用可以在 `10:01` 费用登记时真记支出。`10:30` 的定盘更正把收盘票面价值
重新打到零，是后续估值事件；它不溯及删除 `10:00` 已经真实发生的套保费用，
但会在日终审计中完整保留 `+3 / -3` 的归因链。

## 主批：开盘和收盘均为零，哪笔费用可核销

票号：`ASIAN-MAIN-001`，执行价 `100`，两段等权。

| 时刻 | 输入变化 | 当时可见价格 | 平均 | 票面价值 | 步进损益 | 归因 |
|---|---|---:|---:|---:|---:|---|
| 09:00 | `MAIN-FIX-96` 早盘先报，标记暂定 | L1=96 | 不完整 | — | — | 原参考价保留 |
| 09:05 | `MAIN-FWD-104` 开盘远期 | 96,104 | 100 | 0 | 首次完整 | 开盘判断来自这对旧价 |
| 10:00 | `MAIN-FWD-110`：104→110 | 96,110 | 103 | 3 | +3 | 远期直接效应 +3，下限交互 0 |
| 10:00:20 | `FILL-MAIN-001` 成交 | 委托 `HEDGE-MAIN-001` 窗口 09:59–10:02 | — | — | — | 数量 10，费用 1.00 |
| 10:01 | 费用登记 | 全部控制通过 | — | — | — | `posted`，分录 `JE-FEE-REG-FEE-MAIN-001-20261204` |
| 10:30 | `MAIN-FIX-88` 更正 96→88 | 88,110 | 99 | 0 | -3 | 平均移动 -4；ReLU 下限交互 +1 |

关键结论：

- **仍可核销的真实费用是 `FILL-MAIN-001` 对应的 ¥1.00 套保费用**，授权号
  `HEDGE-MAIN-001`，经纪成交时间 `2026-12-04T10:00:20+08:00`。
- 这笔费用在 `10:01` 即可记为支出；费用台自身没有遗留 `pending_review`。
  `10:00` 匹配快照中的 `96` 仍带 `provisional=true`，这正是当时交易员可见的暂定旧价；
  `10:30` 的正式更正 `88` 已到达并完成日终核验，因此不存在“等更正才能核”的费用挂起项。
  若风险岗另有套保有效性复盘，那是独立风险流程，不构成费用台的待查挂账，也不溯及否定已真实发生的费用。
- `10:30` 更正后收盘账面为零，只说明最终期权内在价值被后续更正抵消；
  不能用 `88` 冒充早盘或 `10:00` 交易员当时看到的 `96`。
- 早盘“开盘价值为零”的判断可以从旧价 `MAIN-FIX-96=96` 与
  `MAIN-FWD-104=104` 看出：`(96+104)/2=100`。
- 原参考价 `96`、更正价 `88`、撤回/更正关系和经纪人实做套保均在
  `runs/demo/main_event_flow/result.json` 与 JSONL 中可查。

### 主批查询命令

```bash
cd /workspace

# 时点重估：早盘只能看到 96/104
python3 -m asian_fee_audit.cli trace \
  --state-dir runs/demo/main_event_flow \
  --as-of 2026-12-04T09:06:00+08:00 | jq '.snapshot | {prices, average, payoff, provisional}'

# 10:00 远期上调后、更正前
python3 -m asian_fee_audit.cli trace \
  --state-dir runs/demo/main_event_flow \
  --as-of 2026-12-04T10:00:30+08:00 | jq '.snapshot | {prices, average, payoff}'

# 日终完整步进链和交互归因
python3 -m asian_fee_audit.cli trace \
  --state-dir runs/demo/main_event_flow | jq '[.steps[] | {
    event_id: .event.event_id,
    old: .before.prices,
    new: .after.prices,
    before_payoff: .before.payoff,
    after_payoff: .after.payoff,
    delta: .delta_payoff,
    attribution: .attribution
  }]'

# 费用登记和会计分录
python3 -m asian_fee_audit.cli fees --state-dir runs/demo/main_event_flow | jq '{
  registrations: [.registrations[] | {
    id: .registration_id, fill: .fill_id, order: .annotated_order_id,
    fee: .fee_amount, status: .status, reasons, matched: .matched_event_id
  }],
  ledger: .accounting_ledger
}'

# 委托和经纪人成交原件
python3 -m asian_fee_audit.cli hedges --state-dir runs/demo/main_event_flow | jq

# 交易员与费用岗分别报账
python3 -m asian_fee_audit.cli report --state-dir runs/demo/main_event_flow --role trader \
  | jq '{open: .trader_report.book_value_open, close: .trader_report.book_value_close,
         open_prices: .trader_report.opening_report.snapshot.prices,
         close_prices: .trader_report.closing_report.snapshot.prices}'
python3 -m asian_fee_audit.cli report --state-dir runs/demo/main_event_flow --role fee \
  | jq '{posted_total: .fee_desk_report.posted_total, pending: .fee_desk_report.pending_ids,
         ledger: .fee_desk_report.accounting_ledger}'
```

## 平日票基线与两个反事实控件

### 1. 正常登记：100 / 106→108

场景：`scenarios/usual_valid.json`，状态目录：`runs/demo/usual_valid/`。

- 首期定盘 `USUAL-FIX-100=100`。
- 远期 `USUAL-FWD-106=106`：平均 103，价值 3。
- 远期 `USUAL-FWD-108=108`：平均 104，价值 4；增量恰为 1。
- 委托 `HEDGE-USUAL-001` 窗口 `09:58–10:05`；成交 `FILL-USUAL-001`
  在 `10:00:30`，收费 1.00；额度 1.00。
- 结果：`posted`，匹配 `USUAL-FWD-108`，生成一条 ¥1.00 费用分录。
- 同一幂等键第二次回调返回 `replayed=true`，登记文件和分录仍各只有一条。

单独运行：

```bash
python3 -m asian_fee_audit.cli run-spec \
  --spec scenarios/usual_valid.json \
  --state-dir runs/demo/usual_valid \
  --reset
```

### 2. 只把 108 上涨放到实际委托窗口之外

场景：`scenarios/usual_timing_outside.json`。

唯一关键改动：`USUAL-FWD-108` 的发布/到达时间改为 `11:00`，
委托窗口和 `10:00:30` 的真实成交保持不变。

结果：

```text
status = pending_review
reasons = ["no_positive_forward_revaluation_inside_actual_order_window"]
matched_event_id = null
accounting entries = 0
```

在成交时刻 `10:01` 的时点视图中，系统仍只看到 `100/106`，价值为 3；
`108` 到 `11:01` 才可见且已在委托窗口外。因此这笔一元费用的**上涨因果核销证据不足**，
费用台必须转待查，不能直接记支出。真实委托、成交和收费记录仍然保留。

```bash
python3 -m asian_fee_audit.cli run-spec \
  --spec scenarios/usual_timing_outside.json \
  --state-dir runs/demo/usual_timing_outside \
  --reset | jq '.fee_outcomes'
```

### 3. 恢复报价后错挂未分配授权号

场景：`scenarios/usual_auth_mismatch.json`。

报价时间线恢复为 `106→108` 位于 `10:00`；经纪成交单
`FILL-USUAL-001-AUTH-MUT` 标注的授权号改为 `HEDGE-OTHER-999`。
该单属于 `ASIAN-OTHER-999`，没有分给 `ASIAN-USUAL-001`。

结果：

```text
status = pending_review
reasons = ["authorization_order_HEDGE-OTHER-999_not_allocated_to_ticket_ASIAN-USUAL-001"]
matched_event_id = USUAL-FWD-108   # 原重估链仍可查、仍匹配价格变化
accounting entries = 0
```

也就是说，重估不会因授权错挂而丢失：`100/108 → 价值4` 和 `+1` 归因仍在；
但费用不得通过一张未分给本票的授权单走账。

```bash
python3 -m asian_fee_audit.cli run-spec \
  --spec scenarios/usual_auth_mismatch.json \
  --state-dir runs/demo/usual_auth_mismatch \
  --reset | jq '.fee_outcomes'

python3 -m asian_fee_audit.cli trace \
  --state-dir runs/demo/usual_auth_mismatch | jq '.steps[2] | {
    event_id: .event.event_id,
    after_payoff: .after.payoff,
    delta: .delta_payoff
  }'
```

## 用另一张票、一张外部成交和另一种发布顺序完整办一回

命令：

```bash
cd /workspace
python3 -m asian_fee_audit.cli run-spec \
  --spec scenarios/custom_alt_external.json \
  --state-dir runs/answer/custom-alt-external \
  --reset
```

该自定义场景满足三个“另一个”：

- **另一张票**：`ASIAN-ALT-EXT-002`，执行价 100。
- **一张外部成交**：`EXT-FILL-ALT-001`，外部经纪人 `EXTERNAL-BROKER-X`，
  外部成交号 `EXT-TRADE-X-7781`，成交 8 手，费用 ¥0.80。
- **另一种发布顺序**：暂定固定价 100 → 远期 102 → 撤回 100 →
  更正固定价 98 → 远期 102 抬至 108；即更正发生在决定性远期上调之前，
  与主批“远期上调在前、首段更正在后”相反。

预期结果：

```json
{
  "summary": {
    "final_payoff": "3",
    "posted_fee_count": 1,
    "posted_fee_amount": "0.80",
    "pending_fee_count": 0,
    "accounting_entry_count": 1
  },
  "fee_outcomes": [
    {
      "registration_id": "FEE-REG-FEE-ALT-EXT-002-001",
      "fill_id": "EXT-FILL-ALT-001",
      "annotated_order_id": "HEDGE-ALT-EXT-002",
      "order_ticket_id": "ASIAN-ALT-EXT-002",
      "fee_amount": "0.80",
      "status": "posted",
      "reasons": [],
      "matched_event_id": "ALT-FWD-108",
      "accounting_entry_id": "JE-FEE-REG-FEE-ALT-EXT-002-001"
    }
  ]
}
```

随后查询原参考价、时点重估和外部套保：

```bash
jq '{
  references: [.original_reference_prices[] | {
    event_id, segment_id, event_type, value, source_time, provisional, replaces_event_id
  }],
  point_in_time: [.point_in_time[] | {
    name, prices: .snapshot.prices, average: .snapshot.average,
    payoff: .snapshot.payoff, complete: .snapshot.complete
  }],
  hedge: .actual_hedge_evidence
}' runs/answer/custom-alt-external/result.json

python3 -m asian_fee_audit.cli fees --state-dir runs/answer/custom-alt-external | jq
python3 -m asian_fee_audit.cli hedges --state-dir runs/answer/custom-alt-external | jq
```

## 产物位置

```text
asian_fee_audit/
  model.py       # 票、事件、委托、成交和时间/金额类型
  valuation.py   # 等权亚式重估、时点视图、步进归因、Shapley/交互残差
  store.py       # JSONL 追加式审计存储
  fees.py        # 费用控制、posted/pending、幂等和会计分录
  scenario.py    # JSON 场景执行和 result.json
  cli.py         # run-spec / trace / fees / hedges / show-result / demo
scenarios/       # 5 个可执行场景
tests/           # 8 个 unittest，覆盖题述全部关键结论、幂等和撤回单
scripts/run_demo.sh
runs/            # 已生成的状态、JSONL 原件和 result.json
```

## 口径备注

- 金额和价格用 `Decimal` 计算；报告 JSON 中金额以字符串保留精确值。
- `source_time` 表示交易所发布或远期生效时间；`received_at` 表示系统到达/处理时间。
  费用匹配窗口使用市场变化的 `source_time` 与成交时间；时点可见性使用 `received_at`。
- 本实现把“窗口内必须存在一笔正向远期重估更新”作为费用与时刻重估链挂钩的控制条件。
  若机构政策允许仅依据更早报价下的存量风险核销，则可在 `fees._find_timing_match`
  中增加“最近完整正价值快照”候选；但题述反事实明确要求检查上涨更新位于窗口外，
  当前严格口径会将其转待查。

## 续作：外部估值底稿更正承接（闭账最后一班）

本仓库在同一估值器上追加了第二个垂直任务，完整手册见
[`WORKPAPER_DESK.md`](WORKPAPER_DESK.md)，一键复跑：

```bash
./scripts/run_workpaper_demo.sh   # known_issues/timing.py + 26 个测试 + 两个底稿场景
```

要点：

- `known_issues/timing.py` 的「旧价盖掉新值」短例已在
  `asian_fee_audit/valuation.py` 中按业务时序修正：早生效晚收的普通价
  （`source_time` 早于已采用版本）只留证、不回退同版本轨迹；修正现场在
  git worktree `.worktrees/valuator-timing`（分支 `fix/late-quote-timing`）。
- 新增 `publication.py`（估值发布台生效链，区分晚收普通价与已确认更正，
  上游证据单独落日志）与 `workpapers.py` + `desk_scenario.py`
  （底稿接收台：学期账期、准许领域、每张底稿权限、单一收件入口、
  更正联与只追加模拟账册、权利凭条预占、锁账、下期移交）。
- 闭账场景 `scenarios/workpaper_close.json` 的落定口径：
  当期仅 `WP-CLOSE-001`（当班重核新联）与 `WP-CLOSE-002`
  （凭条预占后按期重核）实际改账；`WP-CLOSE-003/004` 本期不承诺，
  移交 `SEM-2027-SPRING` 并在承接底稿上建立更正联；原账保留对照。
  产物在 `runs/answer/workpaper-close/` 与 `runs/answer/workpaper-normal/`。
