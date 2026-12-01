# 交付报告：分批申赎高水位台账 —— 两处开销修复与申赎链路实测

日期：2026-12-01　分支：`main`（工作区交付，未提交 commit）

## 0. 任务要求与结论速览

题目要求修复两处复杂度开销，并保证业务语义、失败原子性、旧卷兼容与 Docker Compose 演示。
本次在既有基线（已具备水位聚合账与线性重放雏形）上，用**行级 SQLite 实测**定位到
结费侧仍残留一处随同水位批数线性增长的物理行写（集合式 `UPDATE batches`），予以消除；
赎回侧确认已是「一条索引区间查询 + O(P) 线性重放」并补上行级计数证据。指定链路
（晚申购 → 多期无费 → 部分赎回 → 再结一期）已在真实 HTTP 服务上逐条断言通过；
旧版 SQLite 卷经旧代码建账、新代码续账的完整兼容核验通过。

| 要求 | 状态 | 证据 |
|---|---|---|
| 固定水位总份额、增加同水位批次，结费实际读写行数不变 | ✅ 已修复并实测 | `COMPLEXITY_OUTPUT.txt` [A]：k=1..48 写行恒 5、读行恒 1、batches 写行 0 |
| 计费期数 F 固定时，赎回查找工作量随已结期 P 线性，计入 SQLite 扫过记录 | ✅ 满足并实测 | `COMPLEXITY_OUTPUT.txt` [B]：F=3、P=10..400，取回记录数严格 = P，EQP 走 `idx_periods_seq` |
| 新批从申购净值起算，申购前期不计入 | ✅ | `LATE_CHAIN_OUTPUT.txt`：晚申购 B1 首次赎回 `periods_scanned=2`（P4/P5），P1-P3 排除 |
| 赎回按入账顺序给逐期明细、精确累计费、扣费损益；退出份额不再结费 | ✅ | 指定链路 P6 总费 110（聚合 110 份而非 150）；收尾赎回费 60/净 240 |
| 结费/赎回入账失败原账照旧 | ✅ | 原有 409 路径 + 新增中途异常回滚测试 `test_redeem_mid_tx_failure_rolls_back` |
| 旧 SQLite 卷继续记账、原回执照常查询、同期同值重报取原回执 | ✅ | `BACKCOMPAT_OUTPUT.txt`：git HEAD 旧代码建卷 → 新代码 18 项核验 + HTTP 复验 |
| Docker Compose 启动并在 /docs 演示指定链路 | ⚠️ 配置就绪、命令等价实测；沙箱无 Docker 守护进程未能实际 `compose up` | `docker-compose.yml`/`Dockerfile` 校验通过；同 CMD 的 uvicorn 全链路实测；`DEMO.md` 第 8 节 + /docs 示例 |
| 交付前核对改动、实测读写量与链路、说明修测待办 | ✅ | 本报告 + 4 份证据输出 + 17 pytest + 808 自测 + 67 复杂度 + 48 链路断言 |

## 1. 修了什么（根因与改动）

### 1.1 结费侧：消除 `batches` 表的逐批物理回写（核心修复）

基线的 `settle()` 已把同一水位的批次聚合到 `water_levels` 一行，水位账 SQL 语句数
与批数无关；但结费末尾仍有一条：

```sql
UPDATE batches SET hwm = ? WHERE hwm < ?;   -- 基线 app/ledger.py:195
```

它在**语句模板**上只有一条，旧自测只用 `set_trace_callback` 比对 water_levels 的
语句序列（且 k=1 与 k=50 时每批 10 份、总份额随 k 增长），没有测量 SQLite
**实际改写的记录行数**。按题目的行级口径（固定各水位份额总量、k 个批次拆分同一水位），
该 UPDATE 会物理修改 k 个批次行：探针实测事务 `total_changes` 增量 = **k+5**
（k=1→6，k=48→53），游标无关；`cursor.rowcount` 恰为 k。这正是
「同水位申购批次越多，期末结费改动的账目行就越多」的残留开销。

修复（`app/ledger.py`，3 处）：

1. **删除结费事务中的 `UPDATE batches SET hwm=...`**。结费现在只写
   events / water_levels（DELETE+UPSERT）/ periods / period_levels，
   单跨越水位时共 5 个表行写、1 个水位账户行读，与 k 完全无关。
2. **赎回以重放水位为唯一权威**：`redeem()` 不再读 `batches.hwm` 做水位扣减，
   直接使用 `_replay_batch_fee()` 按 `sub_seq < period.seq < redeem_seq`
   推演返回的 `hwm`。批次当前水位本就是期日志的纯函数，语义不变；
   同时天然兼容旧卷中被旧版同步过、升级后不再更新的陈旧 `batches.hwm`。
3. 更新模块文档字符串，写明行级复杂度口径与旧卷兼容策略。

`batches.hwm` 列与 `idx_batches_hwm` 索引保留（schema 不变，旧库 `CREATE TABLE
IF NOT EXISTS` 直接打开；申购仍写入初始水位），不做破坏性迁移。

修复后同一探针（产品化为 `scripts/complexity_check.py`）实测：k=1..48、
总份额固定 2400，写行数恒为 **5**、读行数恒为 **1**、batches 写行恒为 **0**、
业务语句恒为 7。脚本内置对照：修复后的结费再手动执行旧 UPDATE，写行数立即变 5+k
（k=16→21），证明测量能检出该线性项。新增 pytest
`tests/test_complexity_rows.py::test_settle_row_footprint_constant_with_batch_count`
参数化 k=1..32 锁死该不变量；另有平盘期写行恒 2 的用例。

### 1.2 赎回侧：确认并固化 O(P) 行级线性扫描（无需改算法，补证据与测试）

基线赎回已是单条区间查询 + 顺序重放，方向正确；本次把题目要求的
「计入 SQLite 扫过的记录」做成可重复测量与回归：

- `scripts/complexity_check.py [B]` 用计数连接代理在游标层统计该重放查询实际取回的
  期记录数，并用 `EXPLAIN QUERY PLAN` 证明走
  `SEARCH periods USING INDEX idx_periods_seq (seq>? AND seq<?)`；
- 构造 **F=3 个固定计费期 + P−F 个平盘期**（nav=90 永不超水位），
  P=10/25/50/100/200/400 时取回记录数与回执 `periods_scanned` 都严格等于 P，
  累计费恒为 10×3/5=6；直接记账耗时 0.76→2.58 ms（P=400）。
- 新增 pytest 参数化 `test_redeem_scanned_records_linear_in_settled_periods`
  （P=10/40/80，F=2）。

这与「多期无费后赎回仍逐期读账」的关系：正确的修法不是缓存费额或只查
`period_levels`（那样工作量会退化为随 F 增长，且无法满足题目明确要求的
「随已结期数次线性增长、计入扫过记录」），而是把逐期 N+1 读账收敛为**一条
索引区间扫描**，扫过全部 P 期（含无费期），计算 O(P)；回执同时给出
`periods_scanned`（P）与 `fee_period_count`（F）两个口径。

### 1.3 指定演示链路与 /docs

- 新增 `scripts/demo_late_chain.sh`：题目动线的命令行实录脚本（时间戳 TAG 可反复跑，
  每步打印 HTTP 码与美化回执，关键预期值写在脚本头部与尾部）。
- 新增 `scripts/late_chain_check.py`：自启真实 uvicorn（:18081 + 独立临时 SQLite），
  对同一链路做 **48 项硬断言**（含 P6 聚合份额=110 而非 150、两次赎回的扫描/费/损益、
  重放头、409、最终勾稽与水位账）。
- `app/main.py`：`/docs` 文案加入完整「晚申购动线」9 步；Swagger 示例新增
  `late_subscribe`、`late_flat_p5`、`late_final_p6`、`late_partial`。
- `DEMO.md` 新增第 8 节（分步点击 + 全部预期数值表）。

### 1.4 兼容性与原子性核验

- 新增 `tests/test_complexity_rows.py` 共 12 用例，含：
  - `test_redeem_mid_tx_failure_rolls_back`：monkeypatch 让重放在事件插入后抛错，
    断言 `write_tx` 回滚后无 redeem 事件、无赎回回执、批次余量与水位份额不变；
  - `test_conflicting_settlement_leaves_ledger_untouched`：同期异值 409 后只有
    首次 settle 事件/期行，同值重放仍取原对象。
- `scripts` 之外做了**真·旧卷升级**核验（`BACKCOMPAT_OUTPUT.txt`）：
  用 `git archive HEAD` 导出修复前代码到 `/tmp/oldversion`，由旧代码建卷
  （OLD-A 100@100 → P1=110 费200 → 赎40@115 费80；OLD-B 50@100 晚入 →
  P2=120 总费320；清 OLD-A 余60 费240；旧版把 `batches.hwm` 同步到 120），
  再用修复后代码打开同一 DB：4 份旧回执与旧进程返回对象逐字相等、OLD-P1/P2
  同值重放取原回执（HTTP 头 `true`）、改报 121 → 409、新增 NEW-P3=125 费50、
  赎回 OLD-B 50 份时无视陈旧 `batches.hwm=120`、按重放水位 125 扣账，
  累计费 250/净 1000，最终勾稽 570=80+240+250、diff=0；并用新代码 uvicorn :8002
  经 HTTP 复验 `/api/periods`、重放头与 `/api/redemptions`（R-000003/006/008）。

## 2. 测了什么（本沙箱实际执行，证据文件均在仓库根）

环境：Linux 容器（Python 3.11.2，无 Docker/root/cap）；依赖装在 `/tmp/pylibs`
（fastapi 0.165.0、pydantic 2.14.4、uvicorn 0.55.0、httpx 0.29.0、pytest 9.2.0，
满足 `requirements*.txt` 区间；Docker 镜像用 python:3.12-slim 另装）。

| # | 命令 | 结果 | 证据 |
|---|---|---|---|
| 1 | `python3 -m pytest tests/ -q`（连跑两遍） | **17 passed**（原 5 + 新 12） | 终端输出 |
| 2 | `python3 scripts/selftest.py` | **808 检查 / 0 失败，退出 0**（含真实 uvicorn HTTP、随机差分、COL 回归、150 期线性） | `SELFTEST_OUTPUT.txt`（最终代码重新生成） |
| 3 | `python3 scripts/complexity_check.py` | **67 检查 / 0 失败，退出 0** | `COMPLEXITY_OUTPUT.txt` |
| 4 | `python3 scripts/late_chain_check.py` | **48 检查 / 0 失败，退出 0** | `LATE_CHAIN_OUTPUT.txt` |
| 5 | `TAG=FINAL BASE=http://127.0.0.1:8000 bash scripts/demo.sh`（全新库 /tmp/demo-final） | 退出 0；9×200、2×409；P1=300、部分赎回 80/600/520、P2=220、清批 240/1500/1260、分数 3/5、reconciled=true | `DEMO_OUTPUT.txt`（重新实测） |
| 6 | `TAG=LATEFINAL BASE=http://127.0.0.1:8001 bash scripts/demo_late_chain.sh`（全新库 /tmp/late-demo） | 退出 0；10×200、1×409；重放头 `x-idempotent-replay: true`；P6=110/shares=110；首赎 scanned=2/费0/净200；终态 water={105:50}、reconciled=true | `LATE_DEMO_OUTPUT.txt` |
| 7 | 旧代码建卷 + 新代码续账 + HTTP :8002 | **18 项 PASS** | `BACKCOMPAT_OUTPUT.txt` |
| 8 | PyYAML 解析 `docker-compose.yml`；核对 Dockerfile 指令 | YAML 合法；服务/端口/卷/healthcheck 正确；7 个关键指令全部存在 | 本报告 §3 |
| 9 | `bash -n` 两个 demo 脚本；`py_compile` 全部 app/scripts | 语法通过 | 终端 |

核对改动的方式：`diff /tmp/oldversion/app/ledger.py /workspace/app/ledger.py`
（`/tmp/oldversion` 来自 `git archive HEAD` 的修复前代码）——生产代码改动仅
`app/ledger.py`（删除 1 条 UPDATE、赎回水位来源改为重放、文档）与
`app/main.py`（/docs 文案与示例，无路由/模型变化）；其余为新增测试/脚本/证据/文档。

## 3. Docker Compose 状态与复现方式

`docker-compose.yml`（单服务 `ledger-api`，`build: .` + `Dockerfile`，
`ports: ["8000:8000"]`，`LEDGER_DB=/data/ledger.db`，命名卷
`ledger-data: batch-fee-ledger-data`，含 python urllib healthcheck）与
`Dockerfile`（python:3.12-slim → 装 requirements → COPY app →
`uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers` +
HEALTHCHECK）均通过静态核对；`.dockerignore` 已排除 `.git`、`*.db`、
`tests/`、`scripts/`、文档与缓存，镜像构建上下文只含所需文件。

本沙箱自身运行在容器内：`which docker/podman` 无结果、无
`/var/run/docker.sock`、`CapEff=0`、非 root 且无 sudo/apt 权限，
**无法在此实际执行 `docker compose up --build`**。已用与容器 `CMD` 完全一致的
uvicorn 命令（同样的 `app.main:app`、host/port、`--proxy-headers`）在本地依赖下
完成全部 HTTP 实测，等价覆盖了容器内运行路径。

在带 Docker 的环境交付后复现：

```bash
cd /workspace
docker compose up --build        # 首次构建；等待 healthcheck healthy
# 浏览器打开 http://localhost:8000/docs
# 按 DEMO.md 第 8 节执行晚申购动线（或宿主机另开终端）：
TAG=LATEFINAL BASE=http://127.0.0.1:8000 bash scripts/demo_late_chain.sh
python3 scripts/late_chain_check.py   # 注：该脚本自启 18081 端口服务，不依赖 compose
docker compose down               # 保留命名卷账本；down -v 才删卷
```

## 4. 待办与限制

1. **待在真实 Docker 宿主执行一次 `docker compose up --build`** 并归档容器内
   `/docs` 动线截图/日志（本沙箱无 Docker 能力，见 §3）。代码与清单已就绪，
   本地同 CMD 全链路已通过。
2. 单 worker + 进程写锁；多 worker/水平扩展需改依赖 SQLite 写锁或迁移 Postgres。
3. 净值仅接受整数分；若上游给元小数需在录入层换算。费额为应计业绩费口径，
   不含资金划转/税费/管理费；无鉴权多租户。
4. 设计取舍：`batches.hwm` 列不再随结费更新（仅申购初值，旧卷可能陈旧），
   当前水位统一由 `periods` 重放得到，`GET /api/batches.hwm` 即重放值。
   若有外部系统直接 SQL 读该列，需改读水位账或新增只读视图/触发器维护。
5. 本次未做 git commit（用户未要求）；工作区文件相对基线提交呈现为
   「索引已清空 + 工作区文件未跟踪」的归档状态，所有交付物均在 `/workspace`
   工作树中，可直接打包/提交。

## 5. 交付物索引

- 代码：`app/ledger.py`（核心修复）、`app/main.py`（/docs 动线与示例）、其余 app 模块未改
- 测试：`tests/test_ledger.py`（5）、`tests/test_complexity_rows.py`（新增 12）
- 脚本：`scripts/complexity_check.py`（新增，行级实测）、
  `scripts/late_chain_check.py`（新增，链路断言）、
  `scripts/demo_late_chain.sh`（新增，动线实录）、
  `scripts/selftest.py`、`scripts/demo.sh`
- 证据：`COMPLEXITY_OUTPUT.txt`、`LATE_CHAIN_OUTPUT.txt`、`LATE_DEMO_OUTPUT.txt`、
  `BACKCOMPAT_OUTPUT.txt`、`SELFTEST_OUTPUT.txt`（重生成）、`DEMO_OUTPUT.txt`（重生成）
- 文档：`README.md`（更新）、`DEMO.md`（新增第 8 节）、`REPORT.md`（本文件）
- 部署：`Dockerfile`、`docker-compose.yml`、`.dockerignore`（均未改，已核对）
