# 分批申赎 · 高水位业绩费回测台账（FastAPI + SQLite + Docker Compose）

回测**同一量化策略**上的分批申购 / 赎回，按高水位规则计提 20% 业绩费，
并给出扣费前后的损益对比。FastAPI 接单、SQLite 留账，Docker Compose 一键启动，
在 `/docs` 中可直接演示题目指定动线：
**晚申购 → 连续多期无费 → 部分赎回 → 再结一期**（外加原有的低位申购 → 结费 → 部分赎回全流程）。

---

## 1. 业务语义（与题目逐条对齐）

| 规则 | 实现 |
|---|---|
| 每批录正整数份额 + 申购净值 | `POST /api/subscriptions`，Pydantic 校验 `shares≥1`、`nav≥1` 的整数；批次号可传或自动生成 `B-000001` |
| 以申购净值为初始高水位 | `batches.hwm = sub_nav`（仅申购时写入），同时写入水位聚合账 `water_levels[sub_nav] += shares` |
| 净值均用费前每份整数分 | 所有 `nav` 字段为整数「分/份」（100 = 1.00 元/份），接口与文档明确单位；不接受小数净值 |
| 费额用精确分数 | 全程 `fractions.Fraction`；SQLite 存分子/分母；回执给 `{numerator, denominator}` + 文本 + 精确十进制 + 元换算 |
| 申赎和结费按入账顺序生效 | 全局 `events.seq` 自增；所有生效判定按 `seq` 比较，写事务 `BEGIN IMMEDIATE` + 进程写锁串行化 |
| 期末录期号和净值，超水位按差额 20% 对剩余份额计费并抬高水位 | `POST /api/settlements`：`fee_per_share = (nav-hwm)/5`，`fee = shares×diff/5`，随后水位聚合账抬到 `nav` |
| 回执给本期总费 | 结费回执 `total_fee`（精确分数）+ 每个水位的明细 |
| 同期同值重报取原回执 | `periods.receipt_json` 保存首次回执；重放返回**逐字相同**的 JSON，响应头 `X-Idempotent-Replay: true` |
| 改报退回、原账照旧 | 同期异值 → `409 period_value_conflict`，事务回滚，不写任何事件/账目 |
| 按批赎回填份额和退出净值，超余量整笔退回 | `POST /api/redemptions`；`shares > remaining` → `409 insufficient_remaining_shares`，不写事件、不改账 |
| 回执给退出份额累计费和扣费损益 | 累计费 = 赎回份额 × 该批经历的各期每份费之和；`net_pnl = shares×(exit_nav-sub_nav) − cumulative_fee` |
| 退出份额此后不再计费 | 赎回立即扣减批次余量与水位聚合份额；赎回扫描期号区间为 `sub_seq < period.seq < redeem_seq` |
| **结费实际读写行数与同水位批数无关（行级口径）** | 水位聚合账 + 结费**不回写 batches 行**；固定水位总份额、把同水位拆成 k 批，结费 `total_changes` 增量恒为 5、读取恒为 1，见 §3 与 `COMPLEXITY_OUTPUT.txt` |
| **赎回查找计费期随已结期数 P 线性，计入 SQLite 扫过记录** | 一条 `idx_periods_seq` 区间索引查询取回窗口内全部期（含无费期），`periods_scanned`=P；固定计费期 F=3、P=10..400 实测扫过记录数严格 = P，见 §3 |
| 新批从申购净值起算，申购前的期不计入 | 重放窗口下界是批次 `sub_seq`；晚申购动线中 P1-P3 早于 B1 入账，首次赎回只扫描 P4/P5（`periods_scanned=2`） |
| 失败原账照旧 / 旧卷可继续记账 / 原回执可查 | 业务拒绝在写事件前抛出；中途异常事务回滚（有回归测试）；schema 不变，旧版 SQLite 卷经新代码继续记账并取原回执（`BACKCOMPAT_OUTPUT.txt`） |

## 2. 快速开始

### Docker Compose（题目指定方式）

```bash
docker compose up --build        # 首次构建并启动
# 浏览器打开 http://localhost:8000/docs
docker compose logs -f           # 看日志
docker compose down              # 停止（命名卷 batch-fee-ledger-data 保留账本）
```

- 容器内服务监听 `0.0.0.0:8000`，宿主映射 `8000:8000`；
- SQLite 账本落在命名卷 `/data/ledger.db`（环境变量 `LEDGER_DB` 可改路径）；
- 内置 `HEALTHCHECK` 与 Compose healthcheck，`GET /healthz` 检查数据库连通性；
- 根路径 `/` 302 跳转到 `/docs`；
- `docker-compose.yml` 与 `Dockerfile` 已通过 YAML 解析与指令核对；本交付沙箱内**没有 Docker 守护进程/CLI**（自身运行在无 capability 的容器里、无 `/var/run/docker.sock`），因此未能在沙箱内实际 `docker compose up`；已用与 Dockerfile `CMD` 完全相同的 `uvicorn app.main:app` 启动服务并跑通全部 HTTP 核验（见 §5、§8 待办）。

### 本地直接运行（无 Docker 时的等价验证方式）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 或带独立测试账本：LEDGER_DB=/tmp/ledger.db uvicorn app.main:app --port 8000
```

### 演示动线

- **题目指定动线（晚申购 → 多期无费 → 部分赎回 → 再结一期）**：
  - `/docs` 手动分步：按 [`DEMO.md`](DEMO.md) 第 8 节「晚申购动线」点击（Swagger 已预填 `late_subscribe` / `late_flat_p5` / `late_final_p6` / `late_partial` 示例与完整文案）；
  - 命令行等价脚本：`TAG=LATEFINAL BASE=http://127.0.0.1:8000 bash scripts/demo_late_chain.sh`
    （带时间戳 TAG 可反复运行；本次实测存档 [`LATE_DEMO_OUTPUT.txt`](LATE_DEMO_OUTPUT.txt)）；
  - 断言式端到端核验（自启 uvicorn + 独立临时库，48 项断言）：
    `python3 scripts/late_chain_check.py`，输出存档 [`LATE_CHAIN_OUTPUT.txt`](LATE_CHAIN_OUTPUT.txt)。
- **原有全流程**（低位申购 → 结费 → 重报/改报 → 部分赎回 → 二期 → 清批 → 精确分数）：
  `TAG=FINAL BASE=http://127.0.0.1:8000 bash scripts/demo.sh`，
  本次实测存档 [`DEMO_OUTPUT.txt`](DEMO_OUTPUT.txt)；手动步骤见 [`DEMO.md`](DEMO.md)。

## 3. 数据模型与两条复杂度约束的落实（含行级实测）

### 表（`app/db.py`，schema 对旧卷向后兼容，`CREATE TABLE IF NOT EXISTS` 幂等）

- `events(seq PK AUTOINCREMENT, kind, ref, payload_json)`：全局入账顺序；
- `batches(batch_id PK, sub_nav, initial_shares, remaining_shares, hwm, sub_seq)`：批次账。
  **`hwm` 列只在申购时写为 `sub_nav`，结费不再回写**；批次当前水位由期日志重放得到
  （列保留是为了兼容旧卷与旧查询，旧版同步过的值在升级后可能陈旧，赎回一律以重放为准）；
- `water_levels(hwm PK, shares)`：**同水位聚合账**——一行 = 一个当前高水位值，
  `shares` = 处于该水位的所有批次剩余份额之和，是水位份额的唯一权威账；
- `periods(period_no PK, nav, seq UNIQUE, total_fee_num/den, receipt_json)`：期账与原回执；
- `period_levels(period_no, seq, hwm_before, nav, diff, shares_at_level,
  fee_per_share_*, fee_*)`：每期每水位的精确费明细；
- `redemptions(redemption_id PK, batch_id, seq, shares, exit_nav, ...,
  cum_fee_*, gross_pnl_*, net_pnl_*, periods_scanned, receipt_json)`：赎回回执留账；
- 索引：`idx_periods_seq`（赎回区间扫描）、`idx_period_levels_seq`、
  `idx_redemptions_batch/seq`、`idx_batches_hwm`（保留）。

### 结费：行级 O(不同水位数)，与同水位批数 k 无关（本次修复点）

结费事务只：

1. 一次 `SELECT nav, receipt_json FROM periods WHERE period_no=?`（同期查重，主键，0/1 行）；
2. 写 1 行 `events`；
3. 一次 `SELECT hwm, shares FROM water_levels ORDER BY hwm ASC`（读取全部**不同水位账户**）；
4. 对每个被跨越的旧水位执行一条 `DELETE`（每个水位 1 行）；
5. 一条 `INSERT ... ON CONFLICT DO UPDATE` 把所有被跨越水位的份额合并抬升到本期 `nav`
   （`excluded` 只带迁入份额，已存在的目标行靠 `ON CONFLICT` 累加，不重复计数）；
6. 写 1 行 `periods` 主表；
7. 每个被跨越水位写 1 行 `period_levels` 明细。

**关键修复**：旧实现（git 基线）在第 5 步后还有一条
`UPDATE batches SET hwm=nav WHERE hwm<nav`。它虽然只有一条 SQL 语句，但 SQLite 会
**物理改写 k 个批次行**——固定水位总份额、把同一水位拆成 k 批时，结费写行数随 k
线性增长，正是题目指出的「同水位批次越多，结费改动的账目行越多」。修复后结费路径
**完全不写 `batches` 表**：批次当前水位是 `periods` 入账日志的纯函数，赎回/台账/汇总
都用 `_replay_batch_fee` 按 seq 推演（旧卷里陈旧的 `batches.hwm` 同样被重放结果覆盖）。

行级实测（`scripts/complexity_check.py`，计数口径：`conn.total_changes` 事务增量 =
SQLite 实际改写表行数；游标 `fetchall/fetchone` 计数 = 实际读取记录数；独立临时库、
固定水位总份额 **2400 份**，k=1..48、每批 2400/k 份，单水位被 nav=101 跨越 1 分）：

| k（同水位批数） | 每批份额 | 结费写行数（total_changes Δ） | 读取行数 | 其中 batches UPDATE 行数 | 业务语句数 |
|---:|---:|---:|---:|---:|---:|
| 1 | 2400 | **5** | **1** | **0** | 7 |
| 2 | 1200 | **5** | **1** | **0** | 7 |
| 4 | 600 | **5** | **1** | **0** | 7 |
| 8 | 300 | **5** | **1** | **0** | 7 |
| 12 | 200 | **5** | **1** | **0** | 7 |
| 16 | 150 | **5** | **1** | **0** | 7 |
| 24 | 100 | **5** | **1** | **0** | 7 |
| 48 | 50 | **5** | **1** | **0** | 7 |

恒定的 5 个写行 = `events` 1 + `water_levels` DELETE 1 + `water_levels` UPSERT 1
+ `periods` 1 + `period_levels` 1；读取 1 行 = `water_levels` 唯一账户（期号查重为空）。

修复前同一口径的探针结果（`/tmp` 诊断，已在本次会话实测）：写行数 = **k+5**
（k=1→6，k=48→53），`batches UPDATE` 的 `rowcount` 恰为 k。`complexity_check.py`
还内置对照：在修复后的结费后手动执行旧的批次回写，写行数立刻变为 `5+k`（k=16 → 21），
证明计数口径能抓到该线性项；平盘期（无水位跨越）写行数恒为 2（events+periods）。
完整 67 项断言与语句级 trace 见 [`COMPLEXITY_OUTPUT.txt`](COMPLEXITY_OUTPUT.txt)。

> 开发中随机差分曾抓到一个真实缺陷：当本期净值恰好等于一个**已存在**的水位账户时，
> 旧 UPSERT 把目标行既有份额又放进 `excluded` 导致重复累计、后续期多计费。
> 已修复并加入确定性回归 `collision_regression`（COL-A/COL-B/COL-P1..P3）。

### 赎回：一条索引区间查询 + O(P) 线性重放，扫描记录数计入 SQLite

赎回回执不依赖缓存的批次累计费，而是执行**一条**查询：

```sql
SELECT period_no, nav, seq FROM periods
WHERE seq > ? AND seq < ? ORDER BY seq ASC;   -- 参数: 批次 sub_seq, 赎回事件 seq
```

执行计划（实测）：`SEARCH periods USING INDEX idx_periods_seq (seq>? AND seq<?)`，
按 seq 顺序取回该批经历的全部已结期（**包括净值未超水位、不触发费的平盘期**），
在 Python 中用精确 `Fraction` 逐期推演 `nav > hwm` 时累加 `(nav-hwm)/5` 并抬水位。
因此：

- 计算/扫描工作量随**已结期数 P** 线性，与实际触发费的期数 F 无关——这正是题目要求的口径；
- 回执 `periods_scanned` = 窗口内期数（= SQLite 该查询扫过并交付的记录数），
  `fee_period_count` = 其中真正触发费的期数，`fee_breakdown` 按入账顺序给逐期明细
  （每份费 + 本次退出份额分摊费）。

行级实测（`complexity_check.py [B]`：单批 100 份 @100；构造 P 个已结期，
**固定 F=3** 个期各抬 1 分计费，其余 P−F 期均为 nav=90 平盘；赎回 10 份）：

| P 已结期 | 回执 scanned | 重放查询实际取回记录 | 计费期 F | 直接记账耗时 | 10 份累计费 |
|---:|---:|---:|---:|---:|---:|
| 10 | 10 | 10 | 3 | 0.76 ms | 6 (=10×3/5) |
| 25 | 25 | 25 | 3 | 0.88 ms | 6 |
| 50 | 50 | 50 | 3 | 0.95 ms | 6 |
| 100 | 100 | 100 | 3 | 1.19 ms | 6 |
| 200 | 200 | 200 | 3 | 1.57 ms | 6 |
| 400 | 400 | 400 | 3 | 2.58 ms | 6 |

`scanned/P` 恒为 1；另有 HTTP+重放的 150 期单调抬升场景（每期差额 1 分 →
每份每期 1/5 分 → 150 期每份累计 30 分），赎回 HTTP 端到端约 **16 ms**
（`SELFTEST_OUTPUT.txt` [5]）。

### 指定链路实测数值（晚申购 → 多期无费 → 部分赎回 → 再结一期）

独立全新账本、真实 uvicorn + HTTP（`LATE_CHAIN_OUTPUT.txt`，48 项断言全过；
命令行脚本实录 `LATE_DEMO_OUTPUT.txt`）：

| 步骤 | 操作 | 实测结果 |
|---|---|---|
| 锚定 | `LATE-EARLY` 50 份 @100 | 水位 100 聚合 50 |
| 申购前期 | P1=96 / P2=98 / P3=99 | 三期总费均 **0**、无水位明细 |
| 晚申购 | `LATE-B1` 100 份 @100（seq 晚于 P3） | 初始水位 100；P1-P3 不计入该批 |
| 申购后期 | P4=99 / P5=100 | 两期总费均 **0**（100 等于水位不触发） |
| 重报/改报 | P3 同值 99 / 异值 100 | 原回执逐字相同 + `X-Idempotent-Replay: true`；改报 **409** |
| 部分赎回 | B1 40 份 @105 | `scanned=2`（仅 P4/P5）、`fee_period_count=0`、累计费 **0**、费前 **200**、扣费 **200**、余 **60**；水位 100 聚合 150→110 |
| 超量退回 | B1 99999 份 | **409** `insufficient_remaining_shares`，详情余量 60，账目不变 |
| 再结一期 | P6=105 | 水位 100 聚合 **110** 份（EARLY 50 + B1 余 60；退出 40 已剔除）；diff 5 → 每份费 1 → **本期总费 110**（错误计入退出份额会是 150） |
| 收尾赎回 | B1 余 60 份 @105 | `scanned=3`（P4/P5/P6）、仅 P6 触发；逐期明细 P6 分摊 **60**；累计费 **60**、费前 **300**、扣费 **240**、余量 0 |
| 勾稽 | `GET /api/summary` | 计费 110 = 赎回归属 0+60 + EARLY 剩余应计 50；`reconciled=true`、`diff=0`；最终水位账仅 `{105:50}` |

### 费账勾稽（`GET /api/summary`）

恒等式（精确分数，差额必须为 0）：

```
各期结费总额 = Σ 每笔赎回回执的退出份额累计费 + Σ 仍持有批次的剩余份额 × 当前每份累计费
```

随机差分（朴素逐批参考模型，种子 1/42/777 各 400 事件，见 `SELFTEST_OUTPUT.txt`
与历史运行记录）、全部脚本场景、指定链路与旧卷升级后 `fee_ledger.reconciled=true`、
`reconciliation_diff=0`。

## 4. HTTP 接口一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 302 → `/docs` |
| GET | `/healthz` | 健康检查 + SQLite `SELECT 1` |
| POST | `/api/subscriptions` | 申购接单（批次号可选；/docs 含晚申购示例） |
| POST | `/api/settlements` | 期末结费 / 同期重放 / 改报 409（/docs 含晚申购动线示例） |
| POST | `/api/redemptions` | 按批赎回（超余量 409 整笔退回；/docs 含晚申购部分赎回示例） |
| GET | `/api/batches` | 批次台账（余量、当前水位（重放值）、每份累计费、已实现费/损益） |
| GET | `/api/periods` | 各期原回执列表 |
| GET | `/api/redemptions` | 赎回回执列表 |
| GET | `/api/events?limit=` | 全局入账事件流（seq 顺序） |
| GET | `/api/summary` | 扣费前后损益对比 + 费账勾稽 + 水位账 + 最近净值盯市 |

错误响应统一为 `{"error":{"code","message","details"}}`：
`404 batch_not_found`、`409 batch_exists / period_value_conflict /
insufficient_remaining_shares`、`422` 参数校验。

## 5. 实测结果（交付前已在本沙箱实际执行，Python 3.11 + fastapi 0.165 / pydantic 2.14 / uvicorn 0.55）

| 验证 | 命令 | 结果（证据文件） |
|---|---|---|
| pytest 回归集（TestClient，含新增行级/原子性用例） | `PYTHONPATH=<deps> python3 -m pytest tests/ -q` | **17 passed**（原 5 + 新增 12），连跑两遍均通过 |
| 端到端自测（真实 uvicorn + SQLite + HTTP，808 项断言） | `python3 scripts/selftest.py` | **808 项全部通过，退出码 0**（[`SELFTEST_OUTPUT.txt`](SELFTEST_OUTPUT.txt)） |
| 两条复杂度约束行级实测（67 项断言 + 对照表） | `python3 scripts/complexity_check.py` | **67 项全部通过，退出码 0**（[`COMPLEXITY_OUTPUT.txt`](COMPLEXITY_OUTPUT.txt)） |
| 指定申赎链路断言核验（自启服务 :18081，48 项） | `python3 scripts/late_chain_check.py` | **48 项全部通过，退出码 0**（[`LATE_CHAIN_OUTPUT.txt`](LATE_CHAIN_OUTPUT.txt)） |
| 指定动线命令行实录（对运行中的 :8001 服务） | `TAG=LATEFINAL BASE=http://127.0.0.1:8001 bash scripts/demo_late_chain.sh` | **退出码 0**，10×200 + 1×409，重放头 `true`（[`LATE_DEMO_OUTPUT.txt`](LATE_DEMO_OUTPUT.txt)） |
| 原有演示动线实录（对运行中的 :8000 服务，全新库） | `TAG=FINAL BASE=http://127.0.0.1:8000 bash scripts/demo.sh` | **退出码 0**，9×200 + 2×409，数值与 §1/旧档一致（[`DEMO_OUTPUT.txt`](DEMO_OUTPUT.txt)） |
| 旧 SQLite 卷兼容（git HEAD 旧代码建账 → 新代码继续 + HTTP :8002） | `/tmp/backcompat/old_create.py` + `new_continue.py` | **18 项全部通过**：旧回执逐字一致、同值重放取原回执、改报 409、新期/新赎回继续、陈旧 `batches.hwm` 被重放纠正、勾稽 0（[`BACKCOMPAT_OUTPUT.txt`](BACKCOMPAT_OUTPUT.txt)） |
| Compose 清单 / Dockerfile 核对 | PyYAML 解析 + 指令核对 | YAML 合法；服务 `ledger-api`、`8000:8000`、命名卷 `ledger-data`→`batch-fee-ledger-data`、healthcheck 齐全；Dockerfile 关键指令齐全 |
| /docs 与 OpenAPI | TestClient `GET /docs`、`/openapi.json`（selftest 内） | 均 200，核心路径齐全，晚申购示例已加入 |

> 说明：本沙箱是一个无 Docker CLI/守护进程、无 `/var/run/docker.sock`、
> 进程 CapEff=0 的容器，无法在这里执行 `docker compose up --build`；
> 所有 HTTP 核验均用 Dockerfile `CMD` 的同一条 uvicorn 命令在本地依赖下完成，
> 依赖声明为兼容区间（`fastapi>=0.115,<1.0` 等），Dockerfile 基于
> `python:3.12-slim` 在构建时安装。在带 Docker 的环境执行
> `docker compose up --build` 即可按 §2 复现 `/docs` 动线。

## 6. 交付文件清单（本次改动）

```
app/
  __init__.py        包说明与版本
  config.py          环境配置、单位与费率常量（LEDGER_DB 等）
  units.py           Fraction 序列化（分数对象/文本/十进制/元）
  errors.py          LedgerError 业务退回异常
  db.py              SQLite schema、连接、写事务与进程写锁（schema 未变，旧卷兼容）
  schemas.py         Pydantic 请求/回执模型与 OpenAPI 示例
  ledger.py          申购/结费/赎回/查询/汇总核心记账（本次修复结费行级开销：
                     删除 settle 中 UPDATE batches.hwm；redeem 以重放水位为准）
  main.py            FastAPI 路由、异常处理、lifespan 建表、/docs 文案与晚申购示例
tests/
  test_ledger.py           pytest 回归（5 用例，原有）
  test_complexity_rows.py   【新增】12 用例：结费行量 k 无关、平盘期、赎回扫描 P 线性、
                           中途失败回滚、同期冲突原账照旧
scripts/
  selftest.py            808 项端到端+差分+结构+性能自测（输出 SELFTEST_OUTPUT.txt）
  complexity_check.py    【新增】67 项行级复杂度实测（total_changes/游标计数/EQP）
  late_chain_check.py    【新增】指定申赎链路 48 项断言式 E2E（自启 uvicorn）
  demo.sh                原有 /docs 同动线命令行演示
  demo_late_chain.sh     【新增】题目指定动线命令行演示（晚申购/多期无费/部分赎回/再结一期）
Dockerfile           python:3.12-slim + uvicorn + HEALTHCHECK
docker-compose.yml   单服务 + 8000 端口 + 命名卷 + healthcheck
requirements.txt / requirements-dev.txt
.dockerignore .gitignore conftest.py
DEMO.md              /docs 分步演示（含新增第 8 节晚申购动线与预期数值）
REPORT.md            【新增】本次交付报告：修了什么、测了什么、待办
COMPLEXITY_OUTPUT.txt   【新增】行级复杂度实测完整输出（67 项）
LATE_CHAIN_OUTPUT.txt   【新增】指定链路 48 项断言输出
LATE_DEMO_OUTPUT.txt    【新增】指定动线脚本实测实录
BACKCOMPAT_OUTPUT.txt   【新增】旧 SQLite 卷兼容核验实录（旧代码建账→新代码续账）
DEMO_OUTPUT.txt         重新实测的原有动线输出（数值与基线一致）
SELFTEST_OUTPUT.txt      用最终代码重新生成的 808 项自测输出
```

## 7. 余项与限制（如实说明）

1. **Docker Compose 未在本沙箱实际启动**：环境内无 `docker`/`podman` 二进制、
   无守护进程 socket、非 root 且无 capability，无法构建/运行镜像。已完成的等价验证：
   用与 Dockerfile `CMD` 相同的 `uvicorn app.main:app` 启动服务，跑通 808 项自测、
   17 项 pytest、48 项指定链路断言与两份演示脚本；`docker-compose.yml` 通过 YAML 解析，
   Dockerfile 为标准 python:3.12-slim 流程，依赖区间在本地 Python 3.11 +
   fastapi 0.165 / pydantic 2.14 / uvicorn 0.55 已实测通过。**待办**：在带 Docker
   的宿主执行 `docker compose up --build`，按 `DEMO.md` 第 8 节在 `/docs` 复演并归档日志。
2. 服务按**单 worker** 部署；写路径有进程锁 + SQLite `BEGIN IMMEDIATE`/WAL/
   `busy_timeout` 保证串行与一致性。多 worker 水平扩展需去掉进程锁并依赖 SQLite 写锁
   （或换 Postgres），当前回测台账场景单 worker 足够。
3. 单位采用题目明确的「费前每份整数分」；若上游净值实际是元的小数，需要先在录入层
   换算为整数分（当前接口拒绝小数净值）。费额是台账口径的**应计业绩费**（精确分数分），
   不模拟真实资金划转、税费或管理费；`/api/summary` 的盯市损益以最近一期净值标记。
4. 未加鉴权与多租户；这是本地回测/演示台账。生产化时应加认证、审计与备份。
5. 随机差分参考模型是独立的朴素逐批实现，与水位聚合实现互为对照；它验证数值等价性，
   但不替代真实行情数据下的策略回测——本系统提供「分批申赎 + 高水位结费 + 扣费损益」
   的记账与回执能力，策略净值序列由期号录入驱动。
6. 本次修复后 `batches.hwm` 不再随结费更新（仅申购初值；旧卷历史值可能陈旧），
   当前水位统一以 `periods` 重放为准；`GET /api/batches.hwm` 返回的就是重放值。
   若后续有外部系统直接读 `batches.hwm` 列，需要改为读重放/水位账，或另加只读视图。
