"""行级复杂度与入账原子性回归（直接打 SQLite，不走 HTTP）。

对应任务的两条硬约束：
1. 固定各水位份额总量、增加同水位批次时，结费实际读写的 SQLite 记录行数不变
   （关键：结费不再逐批/集合回写 batches.hwm，否则写行数随 k 线性增长）；
2. 实际计费期数 F 固定时，赎回重放扫描的记录数随已结期数 P 线性增长，
   计数口径为 SQLite 游标实际取回的期记录数（走 idx_periods_seq 区间扫描）；
3. 赎回入账中途失败时事务回滚，events/redemptions/批次余量/水位账原样。
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from fractions import Fraction
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="fee-ledger-rows-"))
os.environ["LEDGER_DB"] = str(_TMP / "rows.db")

import pytest  # noqa: E402

import app.config as cfg  # noqa: E402
import app.db as dbmod  # noqa: E402
import app.ledger as led  # noqa: E402


# --------------------------------------------------------------------------- #
# 轻量行计数连接（与 scripts/complexity_check.py 同一口径）
# --------------------------------------------------------------------------- #

class _Stmt:
    def __init__(self, sql: str, dml_rowcount: int):
        self.sql = sql
        self.dml_rowcount = dml_rowcount
        self.read_rows = 0


class _CountCursor:
    def __init__(self, cur: sqlite3.Cursor, stmt: _Stmt):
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

    @property
    def lastrowid(self):
        return self._cur.lastrowid


class _CountConn:
    def __init__(self, conn: sqlite3.Connection):
        self._conn = conn
        self.statements: list[_Stmt] = []

    def execute(self, sql: str, params=()):
        cur = self._conn.execute(sql, params) if params != () else self._conn.execute(sql)
        stmt = _Stmt(sql, int(cur.rowcount if cur.description is None else -1))
        self.statements.append(stmt)
        return _CountCursor(cur, stmt)

    def __getattr__(self, name):
        return getattr(self._conn, name)

    @property
    def total_changes(self) -> int:
        return self._conn.total_changes

    def close(self):
        self._conn.close()


@pytest.fixture
def temp_db(monkeypatch):
    db_path = Path(tempfile.mkdtemp(prefix="fee-rows-case-")) / "case.db"
    monkeypatch.setattr(cfg, "DB_PATH", str(db_path))
    dbmod.init_db()
    return db_path


def _frac(d: dict) -> Fraction:
    return Fraction(d["numerator"], d["denominator"])


# --------------------------------------------------------------------------- #
# [1] 结费行量与同水位批数无关（固定总份额）
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("k", [1, 2, 4, 8, 16, 32])
def test_settle_row_footprint_constant_with_batch_count(temp_db, k):
    total = 640  # 每个 k 都整除：640/k 为每批份额，水位总份额恒为 640
    assert total % k == 0
    per = total // k

    seed = dbmod.connect()
    seed.execute("BEGIN IMMEDIATE")
    for i in range(k):
        led.subscribe(seed, f"RW-K{k}-B{i:02d}", per, 100)
    seed.execute("COMMIT")
    seed.close()

    conn = _CountConn(dbmod.connect())
    conn.execute("BEGIN IMMEDIATE")
    changes0 = conn.total_changes
    receipt, replayed = led.settle(conn, f"RW-K{k}-P1", 101)
    changes1 = conn.total_changes
    conn.execute("COMMIT")

    write_rows = changes1 - changes0
    read_rows = sum(s.read_rows for s in conn.statements)
    batches_writes = sum(
        s.dml_rowcount for s in conn.statements
        if " ".join(s.sql.lower().split()).startswith("update batches ")
    )
    conn.close()

    assert replayed is False
    assert _frac(receipt["total_fee"]) == Fraction(total, 5)  # 640 × 1 分 × 20%
    assert receipt["affected_water_levels"] == 1
    # 行级不变量：无论 k 多大，结费只写 5 行、读 1 行、绝不回写 batches。
    assert write_rows == 5
    assert read_rows == 1
    assert batches_writes == 0


def test_settle_row_footprint_unchanged_for_flat_period(temp_db):
    """不跨越任何水位的平盘期：只写 event+periods 两行，同样与批数无关。"""
    seed = dbmod.connect()
    seed.execute("BEGIN IMMEDIATE")
    for i in range(10):
        led.subscribe(seed, f"RW-FLAT-B{i:02d}", 7, 100)  # 合计 70 份 @100
    seed.execute("COMMIT")
    seed.close()

    conn = _CountConn(dbmod.connect())
    conn.execute("BEGIN IMMEDIATE")
    c0 = conn.total_changes
    receipt, _ = led.settle(conn, "RW-FLAT-P1", 90)  # nav < hwm，零费
    c1 = conn.total_changes
    conn.execute("COMMIT")
    assert c1 - c0 == 2  # events + periods
    assert receipt["total_fee"]["numerator"] == 0
    assert receipt["levels"] == []
    conn.close()


# --------------------------------------------------------------------------- #
# [2] 赎回扫描记录数随已结期数 P 线性，与计费期数 F 无关
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("p", [10, 40, 80])
def test_redeem_scanned_records_linear_in_settled_periods(temp_db, p):
    fee_periods = 2  # 固定只有 2 期真正抬水位计费
    seed = dbmod.connect()
    seed.execute("BEGIN IMMEDIATE")
    led.subscribe(seed, "RW-LIN-B1", 100, 100)
    for i in range(1, p + 1):
        nav = 100 + i if i <= fee_periods else 90
        led.settle(seed, f"RW-LIN-P{i:04d}", nav)
    seed.execute("COMMIT")
    seed.close()

    conn = _CountConn(dbmod.connect())
    conn.execute("BEGIN IMMEDIATE")
    receipt = led.redeem(conn, "RW-LIN-B1", 10, 200)
    conn.execute("COMMIT")

    replay = [
        s for s in conn.statements
        if "from periods" in " ".join(s.sql.lower().split()) and "seq >" in s.sql.lower()
    ]
    fetched = sum(s.read_rows for s in replay)
    conn.close()

    assert receipt["periods_scanned"] == p
    assert fetched == p  # SQLite 扫过并交付的期记录数 == 已结期数
    assert receipt["fee_period_count"] == fee_periods
    assert _frac(receipt["cumulative_fee"]) == Fraction(10 * fee_periods, 5)


# --------------------------------------------------------------------------- #
# [3] 入账失败整笔回滚，原账照旧
# --------------------------------------------------------------------------- #

def test_redeem_mid_tx_failure_rolls_back(temp_db, monkeypatch):
    seed = dbmod.connect()
    seed.execute("BEGIN IMMEDIATE")
    led.subscribe(seed, "RW-ROLL-B1", 50, 100)
    led.settle(seed, "RW-ROLL-P1", 110)  # 水位 100 → 110，聚合 50 份
    seed.execute("COMMIT")
    seed.close()

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated replay failure after event insert")

    monkeypatch.setattr(led, "_replay_batch_fee", boom)

    with pytest.raises(RuntimeError, match="simulated replay failure"):
        with dbmod.write_tx() as conn:
            led.redeem(conn, "RW-ROLL-B1", 10, 120)

    # 事件流里没有这笔 redeem（事件插入随事务回滚）。
    conn = dbmod.read_conn()
    try:
        redeem_events = conn.execute(
            "SELECT COUNT(*) AS n FROM events WHERE kind='redeem'"
        ).fetchone()["n"]
        redeem_rows = conn.execute("SELECT COUNT(*) AS n FROM redemptions").fetchone()["n"]
        batch = conn.execute(
            "SELECT remaining_shares, hwm FROM batches WHERE batch_id='RW-ROLL-B1'"
        ).fetchone()
        wl = conn.execute(
            "SELECT shares FROM water_levels WHERE hwm=110"
        ).fetchone()
    finally:
        conn.close()

    assert redeem_events == 0
    assert redeem_rows == 0
    assert batch["remaining_shares"] == 50  # 余量未扣
    assert wl is not None and wl["shares"] == 50  # 水位聚合份额未动


def test_conflicting_settlement_leaves_ledger_untouched(temp_db):
    """同期异值 409 路径在业务层拒绝、事务回滚：原回执与账目不变。"""
    with dbmod.write_tx() as conn:
        r1, replay1 = led.settle(conn, "RW-CONF-P1", 110)
        assert replay1 is False
    with pytest.raises(led.LedgerError) as ei:
        with dbmod.write_tx() as conn:
            led.settle(conn, "RW-CONF-P1", 112)
    assert ei.value.status_code == 409
    assert ei.value.code == "period_value_conflict"

    conn = dbmod.read_conn()
    try:
        periods = conn.execute("SELECT nav, receipt_json FROM periods").fetchall()
        events = conn.execute("SELECT kind FROM events ORDER BY seq").fetchall()
    finally:
        conn.close()
    assert len(periods) == 1 and int(periods[0]["nav"]) == 110
    assert [e["kind"] for e in events] == ["settle"]  # 改报事件未入账
    # 同值重放仍取原回执对象。
    with dbmod.write_tx() as conn:
        r2, replay2 = led.settle(conn, "RW-CONF-P1", 110)
    assert replay2 is True and r2 == r1
