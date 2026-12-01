# /docs 演示指南

启动服务后打开 <http://localhost:8000/docs>（根路径 `/` 会 302 跳到 `/docs`）。
Swagger UI 中每个接口都带中文说明和预填示例，按下面顺序点 **Try it out → Execute** 即可。

> 单位约定：净值一律是**费前、每份、整数分**（`100 = 1.00 元/份`，`110 = 1.10 元/份`）；
> 费额/损益以**分**为单位，用精确分数 `{numerator, denominator}` 表示。
>
> 同一份账本里固定批次号/期号重复执行会得到原回执或 409；想反复演示请用全新卷
> （`docker compose down -v` 后重新 up，或换 `LEDGER_DB`），或直接用带时间戳 ID 的
> 命令行脚本 `bash scripts/demo_late_chain.sh` / `bash scripts/demo.sh`。

## 0. 启动

```bash
docker compose up --build        # 推荐；http://localhost:8000/docs
# 或本地：pip install -r requirements.txt && uvicorn app.main:app --host 0.0.0.0 --port 8000
```

---

## 第一部分：基础动线（低位申购 → 结费 → 部分赎回）

## 1. 低位申购一批（初始高水位 = 申购净值）

`POST /api/subscriptions`，选择示例 **low_subscribe**：

```json
{ "batch_id": "DEMO-B1", "shares": 100, "nav": 100 }
```

回执：`batch_id=DEMO-B1`，`initial_hwm=100`，`remaining_shares=100`。

## 2. 期末结费（净值高于水位，按差额 20% 计费并抬水位）

`POST /api/settlements`，示例 **settle_up**：

```json
{ "period": "DEMO-P1", "nav": 110 }
```

回执关键值：

- `total_fee = 200/1 分`（= 100 份 × (110−100) 分 × 20%）；
- `levels[0]`：`hwm_before=100, shares=100, diff=10, fee_per_share=2/1, fee=200/1`；
- `affected_water_levels=1`。

## 3. 幂等重报与改报退回

- 再发一次完全相同的 `{"period":"DEMO-P1","nav":110}`：返回**与第 2 步逐字相同的原回执**，
  响应头带 `X-Idempotent-Replay: true`。
- 改报 `{"period":"DEMO-P1","nav":112}`：HTTP **409**
  `error.code = period_value_conflict`，原账不变；`GET /api/periods` 中 P1 仍是 110/总费 200。

## 4. 部分赎回（回执给退出份额累计费与扣费损益）

`POST /api/redemptions`，示例 **partial_redeem**：

```json
{ "batch_id": "DEMO-B1", "shares": 40, "exit_nav": 115 }
```

| 字段 | 值 | 含义 |
|---|---|---|
| `cumulative_fee` | `80/1` 分 | 40 份 × 每份费 2（P1 差额 10×20%） |
| `gross_pnl` | `600/1` 分 | 40 × (115−100) 费前损益 |
| `net_pnl` | `520/1` 分 | 600 − 80 扣费损益 |
| `remaining_shares` | 60 | 批次剩余 |
| `periods_scanned` | 1 | 线性重放的已结期数 |

## 5. 超余量整笔退回

```json
{ "batch_id": "DEMO-B1", "shares": 99999, "exit_nav": 115 }
```

→ HTTP **409** `insufficient_remaining_shares`，`details.remaining_shares=60`；
`GET /api/batches` 中余量仍是 60，没有任何账目变动。

## 6. 二期结费与清批（验证退出份额不再计费）

```json
POST /api/settlements   { "period": "DEMO-P2", "nav": 120 }
```

P1 后水位已抬到 110，且第 4 步已退出 40 份，故本期只对剩余 60 份计费：
`total_fee = 60 × (120−110) × 20% = 120 分`。

```json
POST /api/redemptions   { "batch_id": "DEMO-B1", "shares": 60, "exit_nav": 125 }
```

线性重放两期（每份费 2 + 2 = 4）：`cumulative_fee=240`，`gross_pnl=1500`，
`net_pnl=1260`，`remaining_shares=0`。

## 7. 精确分数与同水位聚合（可选延伸）

```json
POST /api/subscriptions { "batch_id": "F-G1", "shares": 3, "nav": 100 }
POST /api/subscriptions { "batch_id": "F-G2", "shares": 7, "nav": 100 }
POST /api/settlements   { "period": "F-P1", "nav": 101 }
```

两个批次同水位 100，结费只产生**一个水位账户明细**（`shares=10`）：
每份费 `1/5` 分、本期总费 `2/1` 分；赎回 F-G1 的 3 份时累计费为精确的 `3/5` 分，
扣费损益 `12/5` 分。行级实测证明：固定水位总份额、把同水位拆成最多 48 批时，
结费实际写行数恒为 5、读行数恒为 1（见 `COMPLEXITY_OUTPUT.txt`）。

---

## 8. 指定主动线：晚申购 → 多期无费 → 部分赎回 → 再结一期

> 这是题目要求在 `/docs` 演示的完整链路。Swagger 中已加入对应预填示例
> （**late_subscribe / late_flat_p5 / late_final_p6 / late_partial**）与接口文案。
> 以下每一步的预期数值都由 `scripts/late_chain_check.py`（48 项断言）与
> `scripts/demo_late_chain.sh` 实测存档（`LATE_CHAIN_OUTPUT.txt` / `LATE_DEMO_OUTPUT.txt`）。

建议使用全新账本（或把下面的 `LATE-` 前缀换成时间戳）。单位仍为整数分。

### 8.1 锚定批次（让同一水位上还有另一批份额）

`POST /api/subscriptions`（示例可手填）：

```json
{ "batch_id": "LATE-EARLY", "shares": 50, "nav": 100 }
```

### 8.2 晚申购之前：连续三期无费

依次 `POST /api/settlements`（示例 **settle_flat** 可改期号/净值）：

```json
{ "period": "LATE-P1", "nav": 96 }
{ "period": "LATE-P2", "nav": 98 }
{ "period": "LATE-P3", "nav": 99 }
```

三期净值都低于水位 100 → 每期回执 `total_fee = 0/1`、`levels = []`、
`affected_water_levels = 0`。这就是「连续多期没触发计费」的历史期。

### 8.3 晚申购：新批从申购净值起算

`POST /api/subscriptions`，示例 **late_subscribe**：

```json
{ "batch_id": "LATE-B1", "shares": 100, "nav": 100 }
```

该批入账序号晚于 P1-P3；它的初始高水位 = 100，**申购前的 P1-P3 以后永远不计入
该批的赎回费重放**（重放窗口下界是 `batches.sub_seq`）。

### 8.4 申购之后：再连续两期无费

```json
{ "period": "LATE-P4", "nav": 99 }
{ "period": "LATE-P5", "nav": 100 }
```

P4 的 99 < 水位 100 不触发；P5 的 100 等于水位也不触发
（高水位规则只对**严格超过**的差额计费）。两期总费均为 0。

### 8.5 原回执查询、同值重报与改报退回

- 重报 `{"period":"LATE-P3","nav":99}`：返回与 8.2 首次回执**逐字相同**的 JSON，
  响应头 `X-Idempotent-Replay: true`；`GET /api/periods` 中 P3 仍是 nav=99/费 0。
- 改报 `{"period":"LATE-P3","nav":100}` → **409** `period_value_conflict`，原账照旧。

### 8.6 多期无费后部分赎回

`POST /api/redemptions`，示例 **late_partial**：

```json
{ "batch_id": "LATE-B1", "shares": 40, "exit_nav": 105 }
```

回执预期（这是本动线的关键观察点）：

| 字段 | 值 | 说明 |
|---|---|---|
| `periods_scanned` | **2** | 只扫描 B1 入账后的 P4、P5；申购前 P1-P3 被 `sub_seq` 下界排除 |
| `fee_period_count` | **0** | 扫描的两期都没超过水位 100，没有计费期 |
| `fee_breakdown` | `[]` | 无逐期费明细（无费期不产生明细行） |
| `cumulative_fee` | `0/1` | 退出 40 份的累计费为 0（精确） |
| `gross_pnl` | `200/1` | 40 × (105−100) = 200 分 |
| `net_pnl` | `200/1` | 200 − 0 |
| `remaining_shares` | `60` | B1 剩余 60 份 |
| `current_hwm` | `100` | 重放水位未被抬升 |

同时水位聚合账 `water_levels[100]` 由 50（EARLY）+100（B1）=150 立即扣减为 **110**。

可顺手验证超量退回：`{"batch_id":"LATE-B1","shares":99999,"exit_nav":105}`
→ 409，`details.remaining_shares=60`，账目不变。

### 8.7 再结一期（验证退出份额不再参与结费）

`POST /api/settlements`，示例 **late_final_p6**：

```json
{ "period": "LATE-P6", "nav": 105 }
```

回执预期：

- `affected_water_levels = 1`，`water_accounts_read = 1`；
- `levels[0]`：`hwm_before=100`、`nav=105`、`diff=5`、**`shares=110`**、
  `fee_per_share = 1/1`、`fee = 110/1`；
- `total_fee = 110/1` 分。

`shares=110` 是本步的核心证据：当前水位 100 上只有 EARLY 的 50 份与 B1 剩余的
60 份；8.6 退出的 40 份已移出水位账。若退出份额仍参与，聚合会是 150、本期费会是 150。

### 8.8 （收尾）赎回 B1 剩余 60 份，拿到逐期计费明细

```json
POST /api/redemptions  { "batch_id": "LATE-B1", "shares": 60, "exit_nav": 105 }
```

回执预期：`periods_scanned=3`（P4/P5/P6）、`fee_period_count=1`；
`fee_breakdown[0]` 为 P6：`hwm_before=100, nav=105, diff=5, fee_per_share=1/1,
fee_for_redeemed_shares=60/1`；`cumulative_fee=60/1`、`gross_pnl=300/1`、
`net_pnl=240/1`、`remaining_shares=0`。

### 8.9 勾稽与留账核对

`GET /api/summary` 预期：

- `fee_ledger.reconciled = true`、`reconciliation_diff = 0/1`；
- `settlement_fees_charged_total = 110/1`（只有 P6 计费）；
- `fees_attributed_to_redeemed = 60/1`（第一笔赎回在 P6 前、费 0；第二笔 60）；
- `fees_accrued_on_remaining = 50/1`（EARLY 50 份在 P6 后水位 105，每份费 1）；
- `water_levels = [{"hwm": 105, "shares": 50}]`；
- `counts = {batches: 2, settled_periods: 6, redemptions: 2, water_level_accounts: 1}`。

`GET /api/redemptions` 中两笔回执按入账顺序排列（40 份费 0 → 60 份费 60）；
`GET /api/periods` 中 P1-P6 原回执均可查，P3/P6 同值重报始终取首次原回执。

命令行一键复演（对已启动的服务）：

```bash
TAG=LATEFINAL BASE=http://127.0.0.1:8000 bash scripts/demo_late_chain.sh
# 或不启动服务、直接跑断言式 E2E（脚本自启 uvicorn + 临时库）：
python3 scripts/late_chain_check.py
```

---

## 9. 扣费前后对比与勾稽（通用）

`GET /api/summary`：

- `realized_comparison`：费前损益 / 已赎回份额累计费 / 扣费后损益；
- `fee_ledger`：结费计费总额 = 已赎回归属费 + 剩余份额应计费，
  `reconciled=true`、`reconciliation_diff=0/1`；
- `water_levels`：当前各水位聚合份额。

> 命令行等价动线见 `scripts/demo.sh`（基础动线，带时间戳 ID，可反复运行）与
> `scripts/demo_late_chain.sh`（题目指定主动线）；完整实测输出分别存档在
> `DEMO_OUTPUT.txt` 与 `LATE_DEMO_OUTPUT.txt`，断言结果见 `LATE_CHAIN_OUTPUT.txt`。
