# 外部估值底稿更正承接手册（闭账前最后一班）

本手册对应 `scenarios/workpaper_close.json`（闭账 deadline 场景）与
`scenarios/workpaper_normal.json`（正常更正实例），并记录第一步对估值器
旧价盖新值缺陷的 worktree 复核与时序修正。全部能力无第三方依赖，
`python3 -m unittest discover -s tests` 共 **26** 个测试通过，
`python3 known_issues/timing.py` 退出码 0。

---

## 0. 一句话回答题眼

**旧报价迟到、且已经出过一笔表时，能把更正送进外部估值底稿的不是估值发布台
本身，也不是那条晚到的旧价，而是底稿接收台的同一收件入口
`INTAKE-RCV-ROOM-2`**：它独立校验「学期账期状态 + 准许接收领域 + 每张
已交阅底稿的角色权限」，只读取估值发布台生效链里的**已确认更正版本**，
并且必须落到以下两条可承诺通道之一——

1. **当班重核完成的新联**：有权重核人在班截止前重核通过，控制人批准，
   收件台在模拟账册中**追加**一张更正联与一条只追加分录；
2. **签署权利凭条预占的待核权益**：凭条先预占接收权益（凭条不批准），
   班截止前完成当班重核即转通道 1；逾期未完成则随锁账**移交下一期控制人**，
   由新学期账期建立承接更正联。

晚收的**普通价**（源时间早于已采用版本、到达更晚）只作为上游证据留痕，
发布链不生成新版本、同版本轨迹不回退，因此它根本不构成送底稿的更正。

---

## 1. 第一步：worktree 检出未改估值器，复核并修正业务时序

按任务要求，先在 git worktree 中检出起始快照那份未改估值器：

```bash
cd /workspace
git switch -c solution/external-workpapers          # 主工作区转到工作分支
git worktree add .worktrees/valuator-timing \
  -b fix/late-quote-timing d1e73ed                  # 未改估值器的干净检出
cd .worktrees/valuator-timing
python3 known_issues/timing.py                      # 先复核短例
```

### 1.1 复核结果（修正前）

`known_issues/timing.py` 在 `usual_valid` 基线（L2：106→108，价值 3→4）后
追加一条「源时间 `09:45`、到达 `10:01:10`、值 107」的早生效晚收普通价，
并在 `10:03` 做点时点查询。旧引擎按到达顺序 last-write-wins：

```text
Control: the current synthetic source is 108 and the calculated payoff is 4.
AssertionError: G1_TIMELINE: delayed older quote changed a valid value: ('107', '3.5')
```

即旧价把已采用的 `108/价值4` 盖成 `107/价值3.5`，同版本估值轨迹倒退。

### 1.2 修正的业务时序规则

改动文件（worktree 与主工作区一致）：

- `asian_fee_audit/valuation.py`
  - `SegmentState` 增加 `source_time`，记录当前已采用版本的生效源时间；
  - 新增 `adoption_decision()`：对普通 `publish`，若该段已有已采用值且
    新事件的 `source_time` **早于**当前采用版本的 `source_time`，判定为
    `suppressed_late_ordinary_quote`——**不修改采用状态**，只在步骤上记录
    拦截原因、当前采用版本、以及朴素覆盖会得到的反事实值
    （`naive_counterfactual`、`regression_prevented=true`）；
  - `build_trace()` 每个事件仍保留独立步骤与全部原始记录，但被压制步骤的
    `after` 等于已采用快照，步进损益为 0；trace 额外输出
    `adopted_event_ids` 与 `late_suppressed_event_ids`；
  - `withdraw` 与 `correct` 是修订工具，始终开启新版本（更正不删旧版本）；
    更正是否「已确认」由发布台/接收台的证据链裁决。
- `asian_fee_audit/model.py`：`MarketEvent` 增加独立的确认证据字段
  `confirmation_status / confirmation_id / confirmed_at / confirmer`
  （默认 `none`，对既有场景完全向后兼容）。

规则要点：**普通报价按源时间单调采用；晚收但源时间更新的报价仍会正常前进**
（有测试 `test_genuinely_newer_quote_arriving_late_still_advances` 覆盖），
被压制的只是「更早生效、却在更新版本已采用之后才到」的普通价。

### 1.3 修正后验证

```bash
cd /workspace/.worktrees/valuator-timing && python3 known_issues/timing.py
# Control: the current synthetic source is 108 and the calculated payoff is 4.
# 退出码 0；worktree 内 8 个旧测试全部 OK。

cd /workspace && python3 known_issues/timing.py   # 主工作区同样退出码 0
```

主工作区随后在该修正引擎上构建两个新台；全量 26 个测试通过。

---

## 2. 估值发布台：生成新旧值生效链

新模块 `asian_fee_audit/publication.py`（`PublicationDesk` 逻辑为纯函数
`build_feed_chain()` + `publish_spec()` 落盘）。它对每个估值 feed
（票 + 事件流 + **单独的更正确认记录** `correction_confirmations`）产出：

| 产物（`runs/answer/<run>/`） | 内容 |
|---|---|
| `pub_evidence.jsonl` | 单独的上游生效证据：每条 `market_event` 与每条 `correction_confirmation` 各一张 `EVID-*`，与派生链分日志存放 |
| `pub_chain.jsonl` | 新旧值生效链节点 `VALV-<票>-S<seq>`：价格/均值/票面价值、`revision_class`、相对前一节点的 `change`（旧值→新值、精确损益差）、更正确认 linkage、发布时间 |
| `pub_late.jsonl` | 被压制的晚收普通价：拦截规则、当前采用版本、朴素反事实 `107→3.5`、实际保留 `108→4`、`regression_prevented` |
| `pub_report.json` | 汇总与全部 manifest，供接收台读取 |

节点分类：

- `initial / ordinary_update`：正常时点取价与更新，`published_at = received_at`；
- `confirmed_correction`：`event_type=correct` 且存在独立 confirmed 证据，
  更正版本的 `published_at` 取**确认时间**（修订流程完成才生效），携带
  `replaces_event_id / confirmation_id / confirmer / confirmed_at`；
- 未确认更正进入 `pending_corrections`，**不生成链节点**，不得送底稿；
- `suppressed_late_ordinary_quote` 只进 `pub_late`，`chain_version_id=null`。

闭账场景发布台汇总（`runs/answer/workpaper-close/pub_report.json`）：
5 个 feed、17 个链节点（含各票不完整首节点）、4 个已确认更正、1 条晚收普通价
压制、22 条上游证据（18 事件 + 4 确认）。

命令：

```bash
python3 -m asian_fee_audit.cli desk-run \
  --spec scenarios/workpaper_close.json \
  --state-dir runs/answer/workpaper-close --reset
# 加 --full 打印含全部链/底稿明细的完整 JSON
```

---

## 3. 底稿接收台：账期、领域、权限与单一收件入口

新模块 `asian_fee_audit/workpapers.py`，编排器
`asian_fee_audit/desk_scenario.py`，CLI 子命令 `desk-run / desk-status`。
存储复用 `JsonlStore`，新增 11 类只追加日志与一个投影快照
`wp_register.json`（当前状态投影；JSONL 日志仍是审计原件）。

### 3.1 三类独立管理对象

1. **学期账期 `periods`**：`SEM-2026-FALL`（closing，班截止
   `2026-12-06T18:00+08:00`，控制人 `RCV-CONTROLLER-CHEN`，
   下期 `SEM-2027-SPRING` 控制人 `RCV-CONTROLLER-LIN-NEXT`）与
   `SEM-2027-SPRING`（open）。锁账是独立动作 `finalize-close`，写
   `wp_locks.jsonl`（`LOCK-SEM-2026-FALL-20261206T1800`，
   `separate_from_upstream_evidence=true`）；锁账后该期任何批准都被
   `period_locked:<lock_id>` 拒绝，锁账动作绝不修改 `pub_*` 证据与链。
2. **准许接收领域 `rooms[].allowed_domains`**：`RCV-ROOM-2` 只准
   `asian_option_valuation`、`teaching_simulation`。`fx_spot_book` 的
   `WP-FX-009` 在同一入口被拒：
   `domain_not_allowed_for_room:RCV-ROOM-2:fx_spot_book`，不建联。
3. **每张底稿的权限 `papers[].permissions`**：`approvers`（谁能批准更正联）、
   `reverifiers`（谁的当班重核有效）、`channels`。收件员
   `INTAKE-CLERK-ZHOU` 尝试批准 WP-CLOSE-001 被拒
   `actor_not_authorized_to_approve_paper:...`；外部旁听人
   `EXTERNAL-AUDITOR-X` 的重核被记为 `verifier_not_authorized`。

### 3.2 单一收件入口与状态机

所有链节点与晚收通知都经 `ReceivingDesk.receive_publication()`
（动作 `present-feed`，带模拟时钟 `at`，按节点 `published_at` / 晚收
`received_at` 做可见性过滤）进入同一个 `wp_inbox.jsonl`，每条带
`single_entry=INTAKE-RCV-ROOM-2`，按 `(paper_id, chain_version_id)`
幂等。状态流转与产物：

```text
链上已确认更正（晚于交阅基线版本）
  ├─ 已有班内有权重核通过            → ready_to_commit
  │     └─ 有权批准人 commit          → correction_posted
  │           写 wp_slips.jsonl（更正联，status=approved, append_only=true）
  │           写 wp_correction_entries.jsonl（模拟账册只追加分录）
  ├─ 有有效签署权利凭条              → reserved_pending_verification
  │     写 wp_entitlements.jsonl（预占待核接收权益）
  │     ├─ 班内重核完成 + 批准        → entitlement converted_to_slip（同 A 轨落联）
  │     └─ 锁账时仍未完成             → entitlement carried_forward
  │           sweep 写 wp_handovers.jsonl（移交下期控制人）
  └─ 无凭条/无重核                    → awaiting_reverification
        └─ 锁账 sweep                 → handed_over → wp_handovers
锁账后/次日：receive-handovers（下期控制人 + 春季承接底稿 + 重核证据）
  → 对 WP-SPRING-CARRY-003/004 建 carryforward_correction 更正联与分录，
    handover 置 accepted_in_next_period。

领域/账期/权限硬闸门失败 → rejected（不建联）。
晚收普通价 → kind=late_ordinary_quote_notice，status=no_paper_effect。
```

原底稿基线在 `wp_originals.jsonl` 中以 `immutable=true` 冻结（含交阅版本
价格与票面价值）；更正联与分录只追加、`does_not_reverse_original_entry=true`，
因此**原账始终提供对照**，任何一张底稿的当前视图都等于
「原基线 + 已批准追加更正」。

### 3.3 从同一入口查哪张底稿真的被改

```bash
python3 -m asian_fee_audit.cli desk-status \
  --state-dir runs/answer/workpaper-close --view papers \
  | jq -r '.[] | [.paper_id,.period_id,.domain,(.changed|tostring),
                   (.correction_count|tostring),(.slip_ids|join(",")),
                   (.original.payoff//"-"),(.latest_view.payoff//"-")] | @tsv'
```

实际输出（本次落定运行）：

```text
WP-CLOSE-001          SEM-2026-FALL    asian_option_valuation true  1 SLIP-WP-CLOSE-001-001          1.5   0.5
WP-CLOSE-002          SEM-2026-FALL    asian_option_valuation true  1 SLIP-WP-CLOSE-002-001          4     2.5
WP-CLOSE-003          SEM-2026-FALL    asian_option_valuation false 0                                2     2
WP-CLOSE-004          SEM-2026-FALL    asian_option_valuation false 0                                2.5   2.5
WP-FX-009             SEM-2026-FALL    fx_spot_book           false 0                                0.11  0.11
WP-SPRING-CARRY-003   SEM-2027-SPRING  asian_option_valuation true  1 SLIP-WP-SPRING-CARRY-003-001  2     1
WP-SPRING-CARRY-004   SEM-2027-SPRING  asian_option_valuation true  1 SLIP-WP-SPRING-CARRY-004-001  2.5   1.5
```

---

## 4. 本期能否承诺：落定的办理方式（三轨）

闭账只剩最后一班（14:00–18:00），四张亚洲票底稿 15:00 已交阅，其中两张的
合法更正在交账后才确认。本台落定并已在场景中**实际执行**的承诺口径：

| 轨 | 适用情形 | 本期是否承诺改底稿 | 本次实例与结果 |
|---|---|---|---|
| **A 当班重核新联** | 更正已确认，班内由有权重核人重核通过、控制人批准 | **是**，当期追加更正联 | `WP-CLOSE-001`：确认 16:10；林重核 16:40（95/106→0.5）；收件员越权批准 16:42 被拒；陈控制人 16:45 批准 → `SLIP-WP-CLOSE-001-001`，**1.5→0.5（Δ-1.0）** |
| **B 凭条预占→按期重核** | 持签署权利凭条，先预占待核权益 | 有条件：锁账前重核+批准则当期承诺 | `WP-CLOSE-002`：凭条 `VOUCHER-CLOSE-002`（15:50 签）；确认 16:15；16:20 入口预占 `ENT-WP-CLOSE-002-01`；王重核 17:10（100/105→2.5）；17:15 批准 → `SLIP-WP-CLOSE-002-001`，**4→2.5（Δ-1.5）**，权益 `converted_to_slip` |
| **B′ 凭条预占→逾期** | 凭条已预占，但班内重核未在 18:00 前完成 | **否**，本期不改原底稿，移交 | `WP-CLOSE-003`：凭条 `VOUCHER-CLOSE-003`（16:00 签，不绑事件的闭账更正权）；确认 17:25；17:35 预占 `ENT-WP-CLOSE-003-02`；17:55 无重核批准被拒；18:00 锁账 sweep → `HANDOFF-SEM-2026-FALL-001`（权益 `carried_forward`）；林 18:20 才重核通过（证据有效但账期已锁）；次日 09:45 下期控制人在 `WP-SPRING-CARRY-003` 建承接联 `SLIP-WP-SPRING-CARRY-003-001`，**2→1（Δ-1）** |
| **C 无凭条逾期** | 无权利凭条且班内未完成重核 | **否**，移交下一期 | `WP-CLOSE-004`：确认 17:45；17:48 收件仅 `awaiting`；18:00 → `HANDOFF-SEM-2026-FALL-002`；次日 09:40 林在新学期重核（100/103→1.5）；09:45 `WP-SPRING-CARRY-004` 建 `SLIP-WP-SPRING-CARRY-004-001`，**2.5→1.5（Δ-1）** |
| **领域负控** | 领域不在接收台准许清单 | 拒绝，不建联 | `WP-FX-009`（`fx_spot_book`）→ `rejected` |
| **时序负控** | 早生效晚收普通价 | 无更正资格，链不回退 | `C1-FWD-LATE-102`（09:40 源时间/16:05 到达/值102）被压制；朴素值 0，采用值保持 1.5，入口留 `no_paper_effect` 通知 |

**本期承诺结论**：

- 当期（`SEM-2026-FALL`）实际被更改的已交阅底稿只有 **`WP-CLOSE-001` 与
  `WP-CLOSE-002`** 两张，均以「已确认更正 + 当班重核新联 + 控制人批准 +
  只追加更正联/分录」落地；
- `WP-CLOSE-003`、`WP-CLOSE-004` 本期**不承诺改账**：一张凭条预占逾期、
  一张无凭条未重核，均生成移交单并把全部生效证据（链版本、确认、凭条、
  重核记录、原基线）交给 `SEM-2027-SPRING` 控制人，次日已在承接底稿上
  实际建立更正联——**迟收的更正没有丢失、也没有违规回写本期账**；
- 七张底稿的原交阅基线全部冻结可查，原账与更正账并列对照；
- 锁账、上游证据、生效链三者分日志、可独立查询，锁账不改动任何上游证据。

正常实例 `scenarios/workpaper_normal.json`（开放账期 `2026-11-20`）保留了
标准更正流程：`WP-NORMAL-001` 交阅值 4，定盘更正 100→98 于 10:40 确认、
10:50 重核、10:55 批准，追加 `SLIP-WP-NORMAL-001-001` 使视图变为 3；
10:56 同一更正重复提交幂等返回，更正联与分录仍各一条；同款晚收 107
被压制并在同一入口留无效果通知。

---

## 5. 一键复跑与验收

```bash
cd /workspace

# 短例 + 全部 26 个测试 + 两个底稿场景 + 关键查询（推荐）
./scripts/run_workpaper_demo.sh

# 只跑测试
python3 -m unittest discover -s tests -v

# 只复核旧价盖新值短例（worktree 与主工作区均可）
python3 known_issues/timing.py

# 原有估值/费用审计全套（8 个旧测试 + 5 个估值场景，已适配新引擎）
./scripts/run_demo.sh
```

常用查询：

```bash
# 收件箱全量（同一入口的每条事项与最终处置）
python3 -m asian_fee_audit.cli desk-status \
  --state-dir runs/answer/workpaper-close --view inbox | jq .

# 更正联 + 模拟账册只追加分录
python3 -m asian_fee_audit.cli desk-status \
  --state-dir runs/answer/workpaper-close --view slips | jq .

# 凭条权益 / 移交单 / 锁账
python3 -m asian_fee_audit.cli desk-status \
  --state-dir runs/answer/workpaper-close --view handovers | jq .

# 发布台生效链与晚收压制
jq -r '.[] | [.version_id,.revision_class,.published_at,(.payoff//"-")] | @tsv' \
  runs/answer/workpaper-close/pub_chain.jsonl
jq '.[] | {event_id, classification, naive: .naive_counterfactual.payoff,
           adopted: .adopted_payoff, prevented: .regression_prevented}' \
  runs/answer/workpaper-close/pub_late.jsonl
```

自动化验收在 `tests/test_workpaper_desk.py`（18 个新测试）：短例子进程、
时序守卫与反事实、链分类/未确认扣留、正常场景幂等、闭账场景全部计数与
每张底稿损益、三轨生命周期、领域/权限/锁账闸门、越权重核拒绝、
重开存储后的同一入口查询与 CLI 视图。

---

## 6. 代码与产物地图

```text
asian_fee_audit/
  valuation.py        # 时序安全的采用规则（本次修正）：晚收普通价压制、application 审计
  model.py            # MarketEvent 增加独立确认证据字段
  store.py            # JsonlStore 增加 pub_*/wp_* 日志种类
  publication.py      # 【新】估值发布台：生效链、分类、单独上游证据、时钟可见性
  workpapers.py       # 【新】底稿接收台：账期/领域/权限、单一收件入口、更正联、
                      #       只追加模拟账册、凭条权益、锁账 sweep、下期移交、查询投影
  desk_scenario.py    # 【新】desk 规格 + 脚本化 agenda（present-feed/reverify/
                      #       commit-slip/finalize-close/receive-handovers）编排
  cli.py              # 【改】新增 desk-run / desk-status
scenarios/
  workpaper_normal.json   # 【新】正常更正实例（开放账期 + 幂等 + 晚收负控）
  workpaper_close.json    # 【新】闭账最后一班：A/B/B'/C + 领域/权限负控
tests/test_workpaper_desk.py  # 【新】18 个测试
scripts/run_workpaper_demo.sh # 【新】一键复跑与打印
scripts/run_demo.sh           # 【改】只跑 5 个估值场景（desk 规格走新脚本）
.worktrees/valuator-timing/   # 【新】git worktree：fix/late-quote-timing 分支上的
                              #       未改估值器检出 + 时序修正复核现场
runs/answer/workpaper-normal/ # 【新】正常场景完整状态与 JSONL 原件
runs/answer/workpaper-close/  # 【新】闭账场景完整状态与 JSONL 原件（wp_result.json 为总报告）
```

## 7. 口径备注

- 所有价格/损益仍用 `Decimal` 精确计算，JSON 报告中以字符串保留；
  时间一律区分 `source_time`（报价生效/源时间）与 `received_at`（到达时间），
  更正版本的发布时间取独立确认时间。
- 接收台不直接改任何既有 JSONL：`wp_inbox/wp_slips/wp_correction_entries/
  wp_entitlements/wp_handovers/wp_locks/wp_reverifications/wp_vouchers/
  wp_originals/wp_transitions` 均为追加日志；`wp_register.json` 只是投影，
  `wp_result.json` 是一次运行的总报告。
- 模拟账册是独立于估值发布台的教学模拟底稿账；它追加的是估值更正联/分录，
  不回写、不冲销原交阅底稿与原估值链。
