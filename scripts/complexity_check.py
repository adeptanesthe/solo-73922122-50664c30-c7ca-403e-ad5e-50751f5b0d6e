#!/usr/bin/env python3
"""两条复杂度约束的**行级实测**脚本（不依赖 FastAPI / HTTP，直接打 SQLite）。

题目要求的不是「SQL 语句条数与批数无关」这种弱保证，而是 SQLite 实际读写的
记录行数：

[A] 结费行量与同水位批数无关
    固定每个水位的份额总量 T，把同一水位拆成 k 个批次（每批 T/k 份），
    对同一个结费场景（nav 跨越该水位 1 分）测量结费事务：
      - write_delta：`conn.total_changes` 在事务前后的增量 = SQLite 实际
        INSERT/UPDATE/DELETE 改写的记录行数（含索引维护之外的表行变化）；
      - read_rows：通过游标实际 fetch 到的记录行数；
      - batches 表被 UPDATE 改写的行数（修复前这里 = k，是线性开销来源）。
    断言：k=1..48 时 write_delta / read_rows / 语句数完全相同，且没有任何
    针对 batches 的写语句。期望值（单个被跨越水位）：写 5 行 =
    events 1 + water_levels DELETE 1 + water_levels UPSERT 1 +
    periods 1 + period_levels 1；读 1 行（water_levels 全部账户，此处 1 行）。

[B] 赎回查找计费期随已结期数 P 线性、与实际计费期数 F 无关
    固定 F=3 个真正抬水位计费的期（每期 nav +1），其余 P-F 期均为不触发的
    平盘期（nav=90，低于水位）。赎回时重放查询是一条 seq 区间索引扫描：
      `SEARCH periods USING INDEX idx_periods_seq (seq>? AND seq<?)`。
    测量该查询游标取回的记录数（= SQLite 扫过并交付的期记录数），断言
    scanned == P（对 P=10..200 严格成立），fee_period_count 恒为 F=3，
    累计费精确 = 赎回份额 × F × 1/5。

用法：
    python3 scripts/complexity_check.py
退出码 0 = 两条约束在行级成立。
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
import time
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.config as cfg  # noqa: E402
import app.db as dbmod  # noqa: E402
import app.ledger as led  # noqa: E402

CHECKS = 0
FAILURES: list[str] = []


def check(cond: bool, name: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILURES.append(f"{name} {detail}")


# --------------------------------------------------------------------------- #
# 计数连接：在游标层统计实际取回行数，在连接层用 total_changes 统计实际改写行
# --------------------------------------------------------------------------- #

class Stmt:
    __slots__ = ("sql", "dml_rowcount", "read_rows")

    def __init__(self, sql: str, dml_rowcount: int):
        self.sql = sql
        self.dml_rowcount = dml_rowcount
        self.read_rows = 0


class CountingCursor:
    def __init__(self, cur: sqlite3.Cursor, stmt: Stmt):
        self._cur = cur
        self._stmt = stmt

    def fetchone(self):
        row = self._cur.fetchone()
        if row is not None:
            self._stmt.read_rows += 1
        return row

    def fetchall(self):
        rows = self._cur.fetchall()
        self._stmt.read_rows += len(rows)
        return rows

    def fetchmany(self, size=None):
        rows = self._cur.fetchmany(size) if size is not None else self._cur.fetchmany()
        self._stmt.read_rows += len(rows)
        return rows

    @property
    def lastrowid(self):
        return self._cur.lastrowid

    @property
    def rowcount(self):
        return self._cur.rowcount

    def __iter__(self):
        return iter(self._cur)


class CountingConn:
    """代理 sqlite3.Connection，记录每条语句的 DML rowcount 与 SELECT 取回行数。"""

    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self.statements: list[Stmt] = []

    def execute(self, sql: str, params=()):
        cur = self._conn.execute(sql, params) if params != () else self._conn.execute(sql)
        dml_rc = cur.rowcount if cur.description is None else -1
        stmt = Stmt(sql, int(dml_rc))
        self.statements.append(stmt)
        return CountingCursor(cur, stmt)

    def set_trace_callback(self, cb):
        self._conn.set_trace_callback(cb)

    def __getattr__(self, name):
        return getattr(self._conn, name)

    @property
    def total_changes(self) -> int:
        return self._conn.total_changes

    def close(self):
        self._conn.close()


def fresh_db(tag: str) -> Path:
    db_path = Path(tempfile.mkdtemp(prefix=f"complex-{tag}-")) / "complex.db"
    cfg.DB_PATH = str(db_path)
    dbmod.init_db()
    return db_path


def norm(sql: str) -> str:
    return " ".join(sql.lower().split())


def is_update_table(sql: str, table: str) -> bool:
    s = norm(sql)
    return s.startswith("update ") and f"update {table} " in s


# --------------------------------------------------------------------------- #
# [A] 结费：固定水位份额总量，批次数量 k 增长
# --------------------------------------------------------------------------- #

TOTAL_SHARES = 2400  # 固定：该水位下所有批次份额之和恒为 2400
K_VALUES = [1, 2, 3, 4, 6, 8, 12, 16, 24, 48]  # 均整除 2400


def check_settle_row_constancy() -> None:
    print("\n[A] 结费行读写量 vs 同水位批数（固定总份额 %d @ hwm=100，本期 nav=101）"
          % TOTAL_SHARES)
    print(f"  {'k':>3} {'shares/k':>8} {'write_rows':>10} {'read_rows':>9} "
          f"{'batches_upd_rows':>16} {'ledger_stmts':>12}")
    rows = []
    for k in K_VALUES:
        assert TOTAL_SHARES % k == 0
        per = TOTAL_SHARES // k
        fresh_db(f"settle-k{k}")

        # 准备阶段用普通连接：k 个批次同以 100 分申购，份额合计固定。
        seed = dbmod.connect()
        seed.execute("BEGIN IMMEDIATE")
        for i in range(k):
            led.subscribe(seed, f"CX-A-K{k}-B{i:03d}", per, 100)
        seed.execute("COMMIT")
        seed.close()

        conn = CountingConn(dbmod.connect())
        conn.execute("BEGIN IMMEDIATE")
        changes0 = conn.total_changes
        receipt, replayed = led.settle(conn, f"CX-A-K{k}-P1", 101)
        changes1 = conn.total_changes
        conn.execute("COMMIT")

        write_rows = changes1 - changes0
        read_rows = sum(st.read_rows for st in conn.statements)
        batches_upd_rows = sum(
            st.dml_rowcount for st in conn.statements if is_update_table(st.sql, "batches")
        )
        # 只统计 ledger 发出的业务语句（排除代理里的 BEGIN/COMMIT）。
        ledger_stmts = [
            st for st in conn.statements
            if not norm(st.sql).startswith(("begin", "commit", "rollback"))
        ]
        fee = Fraction(receipt["total_fee"]["numerator"],
                       receipt["total_fee"]["denominator"])
        check(not replayed, f"k={k} 首次结费非重放")
        check(fee == Fraction(TOTAL_SHARES, 5),
              f"k={k} 总费 = {TOTAL_SHARES}×1/5 = {TOTAL_SHARES // 5}",
              f"got {fee}")
        check(receipt["affected_water_levels"] == 1
              and receipt["water_accounts_read"] == 1,
              f"k={k} 仅 1 个水位账户被读/跨越")
        rows.append((k, per, write_rows, read_rows, batches_upd_rows, len(ledger_stmts)))
        print(f"  {k:>3} {per:>8} {write_rows:>10} {read_rows:>9} "
              f"{batches_upd_rows:>16} {len(ledger_stmts):>12}")
        conn.close()

    write_set = {r[2] for r in rows}
    read_set = {r[3] for r in rows}
    batch_upd_set = {r[4] for r in rows}
    stmt_set = {r[5] for r in rows}
    check(write_set == {5},
          "结费事务实际改写行数恒定为 5（events/water DELETE/water UPSERT/periods/"
          "period_levels 各 1 行），不随 k 增长",
          f"observed={sorted(write_set)}")
    check(read_set == {1},
          "结费游标实际读取行数恒定为 1（water_levels 一个账户行；期号查重为空）",
          f"observed={sorted(read_set)}")
    check(batch_upd_set == {0},
          "结费路径完全不写 batches 表（消除 k 行批次水位回写开销）",
          f"observed={sorted(batch_upd_set)}")
    check(stmt_set == {7},
          "结费业务语句条数恒定为 7（期号查重 SELECT + event INSERT + 水位 SELECT + "
          "DELETE + UPSERT + periods INSERT + period_levels INSERT；单跨越水位各一条）",
          f"observed={sorted(stmt_set)}")

    # 反证对照（方法论说明）：若恢复旧的 `UPDATE batches SET hwm=nav WHERE hwm<nav`，
    # 写行数会变成 5+k。这里用一条裸 SQL 在同一批数据上演示该行数口径，
    # 证明计数工具确实能抓到线性开销。
    fresh_db("settle-contrast")
    seed = dbmod.connect()
    seed.execute("BEGIN IMMEDIATE")
    k = 16
    for i in range(k):
        led.subscribe(seed, f"CX-CTL-B{i:03d}", TOTAL_SHARES // k, 100)
    seed.execute("COMMIT")
    seed.close()
    ctl = CountingConn(dbmod.connect())
    ctl.execute("BEGIN IMMEDIATE")
    c0 = ctl.total_changes
    led.settle(ctl, "CX-CTL-P1", 101)
    # 手动模拟旧实现的批次水位回写（当前交付代码已不含此语句）。
    ctl.execute("UPDATE batches SET hwm = 101 WHERE hwm < 101")
    c1 = ctl.total_changes
    ctl.execute("COMMIT")
    ctl.close()
    legacy_style_writes = c1 - c0
    check(legacy_style_writes == 5 + k,
          f"对照：保留逐批/集合回写 batches 时写行数 = 5+k = {5 + k}（工具可检出线性项）",
          f"observed={legacy_style_writes}")


# --------------------------------------------------------------------------- #
# [B] 赎回：F 个计费期固定，P 个已结期增长，SQLite 扫过记录数 = P
# --------------------------------------------------------------------------- #

FEE_PERIODS = 3
P_VALUES = [10, 25, 50, 100, 200, 400]


def check_redeem_linear_scan() -> None:
    print(f"\n[B] 赎回重放扫描量 vs 已结期数 P（固定实际计费期 F={FEE_PERIODS}，"
          f"其余期平盘不触发）")
    print(f"  {'P':>4} {'scanned':>8} {'fetched_by_replay':>17} {'fee_periods':>11} "
          f"{'ms':>8} {'cum_fee(10份)':>13}")
    ratios = []
    for p in P_VALUES:
        fresh_db(f"redeem-p{p}")
        seed = dbmod.connect()
        seed.execute("BEGIN IMMEDIATE")
        led.subscribe(seed, "CX-B-LIN", 100, 100)
        for i in range(1, p + 1):
            nav = 100 + i if i <= FEE_PERIODS else 90  # 前 F 期各抬 1 分；之后全平盘
            led.settle(seed, f"CX-P{i:04d}", nav)
        seed.execute("COMMIT")
        seed.close()

        conn = CountingConn(dbmod.connect())
        conn.execute("BEGIN IMMEDIATE")
        t0 = time.perf_counter()
        receipt = led.redeem(conn, "CX-B-LIN", 10, 200)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        conn.execute("COMMIT")

        replay_stmts = [
            st for st in conn.statements
            if "from periods" in norm(st.sql) and "seq >" in norm(st.sql)
        ]
        replay_fetched = sum(st.read_rows for st in replay_stmts)
        conn.close()

        fee = Fraction(receipt["cumulative_fee"]["numerator"],
                       receipt["cumulative_fee"]["denominator"])
        check(receipt["periods_scanned"] == p,
              f"P={p} 回执 periods_scanned == P",
              f"got {receipt['periods_scanned']}")
        check(replay_fetched == p,
              f"P={p} 重放查询实际取回（SQLite 扫过并交付）记录数 == P",
              f"got {replay_fetched}")
        check(receipt["fee_period_count"] == FEE_PERIODS,
              f"P={p} 实际触发费期数恒为 F={FEE_PERIODS}",
              f"got {receipt['fee_period_count']}")
        check(fee == Fraction(10 * FEE_PERIODS, 5),
              f"P={p} 10 份累计费 = 10×{FEE_PERIODS}×1/5 = 6",
              f"got {fee}")
        check(elapsed_ms < 2000, f"P={p} 赎回直接记账耗时 {elapsed_ms:.1f}ms < 2000ms")
        ratios.append(replay_fetched / p)
        print(f"  {p:>4} {receipt['periods_scanned']:>8} {replay_fetched:>17} "
              f"{receipt['fee_period_count']:>11} {elapsed_ms:>8.2f} {str(fee):>13}")

    check(all(abs(r - 1.0) < 1e-9 for r in ratios),
          "扫描记录数/P 恒为 1：工作量随已结期数严格线性，与计费期数 F 无关",
          f"ratios={ratios}")

    # 打印重放查询的执行计划，证明走 seq 唯一索引区间扫描而非全表逐期查询。
    plan_conn = dbmod.connect()
    try:
        plan_rows = plan_conn.execute(
            "EXPLAIN QUERY PLAN SELECT period_no, nav, seq FROM periods "
            "WHERE seq > ? AND seq < ? ORDER BY seq ASC",
            (1, P_VALUES[-1] + 2),
        ).fetchall()
        for row in plan_rows:
            print("  EQP:", tuple(row))
        plan_text = " ".join(str(r[-1]) for r in plan_rows)
        check("USING INDEX idx_periods_seq" in plan_text,
              "赎回重放走 idx_periods_seq 索引区间扫描（一条查询取回全部适用期）",
              plan_text)
    finally:
        plan_conn.close()


def main() -> int:
    print("=" * 78)
    print(" 复杂度行级实测：结费行量与同水位批数无关 / 赎回扫描随已结期数线性")
    print(" 计数口径：total_changes 增量 = SQLite 改写表行数；游标 fetch 行数 = 读取记录数")
    print("=" * 78)
    check_settle_row_constancy()
    check_redeem_linear_scan()
    print("\n" + "=" * 78)
    print(f"检查项 {CHECKS} 个，失败 {len(FAILURES)} 个")
    if FAILURES:
        for f in FAILURES:
            print("  - " + f)
        print("COMPLEXITY CHECK FAILED")
        return 1
    print("COMPLEXITY CHECK OK：两条行级复杂度约束均成立")
    return 0


if __name__ == "__main__":
    sys.exit(main())
