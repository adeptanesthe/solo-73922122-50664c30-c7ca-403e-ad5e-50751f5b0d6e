#!/usr/bin/env python3
"""题目指定申赎链路的**断言式端到端核验**（真实 uvicorn + SQLite + HTTP）。

链路（与 scripts/demo_late_chain.sh、DEMO.md「晚申购动线」完全一致）：
  1. 锚定批次 LCHK-EARLY 50 份 @100；
  2. P1=96 / P2=98 / P3=99：晚申购之前的连续三期，全部零费；
  3. 晚申购 LCHK-B1 100 份 @100（入账序号晚于 P1-P3，申购前的期不计入）；
  4. P4=99 / P5=100：申购后仍连续两期无费（100 等于水位不触发）；
  5. P3 同期同值重报取原回执（响应头 true）；P3 改报 100 → 409；
  6. B1 部分赎回 40 份 @105：扫描 P4/P5 共 2 期、0 期触发、累计费 0、
     费前损益 200、扣费损益 200、余量 60；超量赎回 409 且余量不变；
  7. 再结一期 P6=105：水位 100 聚合仅剩 EARLY 50 + B1 余 60 = 110 份，
     差额 5 → 每份费 1 → 本期总费 110（退出的 40 份不参与）；
  8. B1 赎回剩余 60 份 @105：扫描 3 期、仅 P6 触发、累计费 60、
     费前 300、扣费 240、余量 0，逐期明细含 P6 的 60 分分摊；
  9. 全程费账勾稽差额 0；原期回执可查、P6 同值重报仍取原回执。

用法：python3 scripts/late_chain_check.py   退出码 0 = 链路全部断言通过。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from fractions import Fraction
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

E2E_DIR = Path(tempfile.mkdtemp(prefix="fee-late-chain-"))
os.environ["LEDGER_DB"] = str(E2E_DIR / "late.db")

import uvicorn  # noqa: E402
from app.main import app  # noqa: E402

HOST = "127.0.0.1"
PORT = 18081
BASE = f"http://{HOST}:{PORT}"

CHECKS = 0
FAILURES: list[str] = []


def check(cond: bool, name: str, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILURES.append(f"{name} {detail}")


def F(obj: dict) -> Fraction:
    return Fraction(int(obj["numerator"]), int(obj["denominator"]))


class Client:
    def call(self, method: str, path: str, body=None):
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode()
                try:
                    payload = json.loads(raw) if raw else None
                except json.JSONDecodeError:
                    payload = raw
                return resp.status, payload, resp.headers
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            try:
                return e.code, json.loads(raw), e.headers
            except json.JSONDecodeError:
                return e.code, raw, e.headers

    def post(self, path, body):
        return self.call("POST", path, body)

    def get(self, path):
        return self.call("GET", path)


def start_server() -> uvicorn.Server:
    cfg = uvicorn.Config(app, host=HOST, port=PORT, log_level="error", lifespan="on")
    server = uvicorn.Server(cfg)
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(300):
        if server.started:
            break
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("uvicorn 启动失败")
    return server


def main() -> int:
    print("=" * 78)
    print(" 指定链路核验：晚申购 → 多期无费 → 部分赎回 → 再结一期（含收尾清批）")
    print(f" 服务 {BASE}  账本 {os.environ['LEDGER_DB']}")
    print("=" * 78)
    server = start_server()
    c = Client()
    try:
        s, h, _ = c.get("/healthz")
        check(s == 200 and h["status"] == "ok", "健康检查 200")
        s, docs, _ = c.call("GET", "/docs")
        check(s == 200 and isinstance(docs, str) and "swagger" in docs.lower(), "/docs 可达")

        # 0) 锚定批次。
        s, early, _ = c.post("/api/subscriptions",
                             {"batch_id": "LCHK-EARLY", "shares": 50, "nav": 100})
        check(s == 200 and early["remaining_shares"] == 50, "锚定批次 EARLY 50 份 @100 入账")

        # 1) 晚申购之前的三期无费。
        p3_receipt = None
        for pid, nav in (("LCHK-P1", 96), ("LCHK-P2", 98), ("LCHK-P3", 99)):
            s, r, _ = c.post("/api/settlements", {"period": pid, "nav": nav})
            check(s == 200 and F(r["total_fee"]) == 0 and r["levels"] == []
                  and r["affected_water_levels"] == 0,
                  f"申购前期 {pid} nav={nav} 连续无费（总费 0、无水位明细）",
                  f"status={s} fee={r.get('total_fee')}")
            if pid == "LCHK-P3":
                p3_receipt = r

        # 2) 晚申购。
        s, b1, _ = c.post("/api/subscriptions",
                          {"batch_id": "LCHK-B1", "shares": 100, "nav": 100})
        check(s == 200 and b1["initial_hwm"] == 100 and b1["seq"] > p3_receipt["seq"],
              "LCHK-B1 晚于 P1-P3 入账，申购净值 100 即初始水位",
              f"b1seq={b1.get('seq')} p3seq={p3_receipt['seq']}")

        # 3) 申购后两期无费。
        for pid, nav in (("LCHK-P4", 99), ("LCHK-P5", 100)):
            s, r, _ = c.post("/api/settlements", {"period": pid, "nav": nav})
            check(s == 200 and F(r["total_fee"]) == 0
                  and r["affected_water_levels"] == 0,
                  f"申购后期 {pid} nav={nav} 仍无费（99<100；100=水位不触发）")

        # 4) 重放 / 改报。
        s, replay, hdr = c.post("/api/settlements", {"period": "LCHK-P3", "nav": 99})
        check(s == 200 and replay == p3_receipt
              and hdr.get("X-Idempotent-Replay") == "true",
              "P3 同期同值重报返回逐字相同的原回执且响应头标记 true")
        s, conflict, _ = c.post("/api/settlements", {"period": "LCHK-P3", "nav": 100})
        check(s == 409 and conflict["error"]["code"] == "period_value_conflict",
              "P3 改报 nav=100 → 409 period_value_conflict")

        # 5) 多期无费后部分赎回 40 份。
        s, red1, _ = c.post("/api/redemptions",
                            {"batch_id": "LCHK-B1", "shares": 40, "exit_nav": 105})
        check(s == 200, "部分赎回 40 份 @105 成功", str(red1)[:200])
        check(red1["periods_scanned"] == 2,
              "首次赎回只扫描 B1 入账后的 P4/P5 共 2 期（申购前 P1-P3 不计入）",
              f"scanned={red1.get('periods_scanned')}")
        check(red1["fee_period_count"] == 0 and red1["fee_breakdown"] == [],
              "扫描的 2 期均未触发费：计费期数 0、逐期明细为空")
        check(F(red1["cumulative_fee"]) == 0, "首次赎回累计费精确为 0",
              str(red1.get("cumulative_fee")))
        check(F(red1["gross_pnl"]) == Fraction(200, 1), "费前损益 = 40×(105-100) = 200",
              str(red1.get("gross_pnl")))
        check(F(red1["net_pnl"]) == Fraction(200, 1), "扣费损益 = 200 - 0 = 200",
              str(red1.get("net_pnl")))
        check(red1["remaining_shares"] == 60 and red1["current_hwm"] == 100,
              "赎回后 B1 余量 60、当前水位仍为 100")

        # 超量整笔退回。
        s, over, _ = c.post("/api/redemptions",
                            {"batch_id": "LCHK-B1", "shares": 99999, "exit_nav": 105})
        check(s == 409 and over["error"]["code"] == "insufficient_remaining_shares"
              and over["error"]["details"]["remaining_shares"] == 60,
              "超量赎回 → 409 且详情余量 60")

        # 6) 再结一期 P6=105：退出份额不再参与。
        s, p6, _ = c.post("/api/settlements", {"period": "LCHK-P6", "nav": 105})
        check(s == 200, "P6 nav=105 结费成功", str(p6)[:200])
        check(p6["affected_water_levels"] == 1 and p6["water_accounts_read"] == 1,
              "P6 跨越 1 个水位账户、读取 1 个水位账户")
        lv = p6["levels"][0]
        check(lv["hwm_before"] == 100 and lv["nav"] == 105 and lv["diff"] == 5,
              "P6 水位明细 100→105、差额 5")
        check(lv["shares"] == 110,
              "P6 计费聚合份额 = EARLY 50 + B1 剩余 60 = 110（退出的 40 份已剔除；"
              "若仍计入应为 150）", f"shares={lv.get('shares')}")
        check(F(lv["fee_per_share"]) == Fraction(1, 1), "每份费 = 5×20% = 1 分")
        check(F(lv["fee"]) == Fraction(110, 1), "P6 水位费 = 110×1 = 110 分")
        check(F(p6["total_fee"]) == Fraction(110, 1), "P6 本期总费 = 110 分",
              str(p6.get("total_fee")))

        # 7) P6 后的汇总勾稽（收尾赎回前）。
        s, summ1, _ = c.get("/api/summary")
        check(s == 200, "GET /api/summary 200")
        wl1 = {w["hwm"]: w["shares"] for w in summ1["water_levels"]}
        check(wl1 == {105: 110}, f"P6 后唯一水位账 105 聚合 110 份，got {wl1}")
        fl1 = summ1["fee_ledger"]
        check(fl1["reconciled"] is True and F(fl1["reconciliation_diff"]) == 0,
              "P6 后费账勾稽差额 0", str(fl1))
        check(F(fl1["settlement_fees_charged_total"]) == 110
              and F(fl1["fees_attributed_to_redeemed"]) == 0
              and F(fl1["fees_accrued_on_remaining"]) == 110,
              "计费 110 = 已赎回归属 0（首次赎回在 P6 前、零费）+ 剩余份额应计 110")
        check(summ1["shares"]["remaining"] == 110
              and summ1["shares"]["total_redeemed"] == 40,
              "份额口径：剩余 110（EARLY50+B1余60）、累计退出 40")

        s, batches, _ = c.get("/api/batches")
        b1row = next(b for b in batches["batches"] if b["batch_id"] == "LCHK-B1")
        early_row = next(b for b in batches["batches"] if b["batch_id"] == "LCHK-EARLY")
        check(b1row["remaining_shares"] == 60 and b1row["hwm"] == 105
              and F(b1row["cumulative_fee_per_share"]) == 1,
              "批次台账 B1：余量 60、当前水位 105、每份累计费 1")
        check(early_row["remaining_shares"] == 50 and early_row["hwm"] == 105,
              "批次台账 EARLY：余量 50、当前水位 105")

        # P6 同值重报仍取原回执（且不受后续赎回影响）。
        s, p6_replay, hdr6 = c.post("/api/settlements", {"period": "LCHK-P6", "nav": 105})
        check(s == 200 and p6_replay == p6 and hdr6.get("X-Idempotent-Replay") == "true",
              "P6 同值重报返回 P6 首次原回执")

        # 8) 收尾赎回 B1 剩余 60 份：逐期明细 + 精确费/损益。
        s, red2, _ = c.post("/api/redemptions",
                            {"batch_id": "LCHK-B1", "shares": 60, "exit_nav": 105})
        check(s == 200, "赎回 B1 剩余 60 份 @105 成功", str(red2)[:200])
        check(red2["periods_scanned"] == 3, "收尾赎回扫描 P4/P5/P6 共 3 期",
              f"scanned={red2.get('periods_scanned')}")
        check(red2["fee_period_count"] == 1, "3 期中仅 P6 触发费")
        bd = red2["fee_breakdown"]
        check(len(bd) == 1 and bd[0]["period"] == "LCHK-P6"
              and bd[0]["hwm_before"] == 100 and bd[0]["nav"] == 105
              and F(bd[0]["fee_per_share"]) == 1
              and F(bd[0]["fee_for_redeemed_shares"]) == 60,
              "逐期计费明细按入账顺序给出 P6：每份费 1、60 份分摊 60 分",
              str(bd))
        check(F(red2["cumulative_fee"]) == Fraction(60, 1),
              "收尾赎回累计费 = 60×1 = 60 分", str(red2.get("cumulative_fee")))
        check(F(red2["gross_pnl"]) == Fraction(300, 1),
              "费前损益 = 60×(105-100) = 300", str(red2.get("gross_pnl")))
        check(F(red2["net_pnl"]) == Fraction(240, 1),
              "扣费损益 = 300 - 60 = 240", str(red2.get("net_pnl")))
        check(red2["remaining_shares"] == 0 and red2["current_hwm"] == 105,
              "B1 余量归零")

        # 9) 最终勾稽与回执留账/顺序。
        s, summ2, _ = c.get("/api/summary")
        wl2 = {w["hwm"]: w["shares"] for w in summ2["water_levels"]}
        check(wl2 == {105: 50}, f"收尾后水位账只剩 EARLY 50 份 @105，got {wl2}")
        fl2 = summ2["fee_ledger"]
        check(fl2["reconciled"] is True and F(fl2["reconciliation_diff"]) == 0,
              "链路结束全局费账勾稽差额 0", str(fl2))
        check(F(fl2["settlement_fees_charged_total"]) == 110
              and F(fl2["fees_attributed_to_redeemed"]) == 60
              and F(fl2["fees_accrued_on_remaining"]) == 50,
              "110 = 两笔赎回归属 0+60 + EARLY 剩余应计 50", str(fl2))
        check(summ2["shares"]["remaining"] == 50
              and summ2["shares"]["total_redeemed"] == 100
              and summ2["counts"]["redemptions"] == 2
              and summ2["counts"]["settled_periods"] == 6,
              "最终份额/计数：剩余 50、累计赎回 100、赎回回执 2、期 6")

        s, reds, _ = c.get("/api/redemptions")
        ids = [r["redemption_id"] for r in reds["redemptions"]]
        fees = [F(r["cumulative_fee"]) for r in reds["redemptions"]]
        check(len(reds["redemptions"]) == 2 and fees == [Fraction(0), Fraction(60)]
              and ids == sorted(ids),
              "赎回回执按入账顺序留账：先 40 份（费 0）后 60 份（费 60）", str(fees))
        s, periods, _ = c.get("/api/periods")
        p3_stored = next(p for p in periods["periods"] if p["period"] == "LCHK-P3")
        check(p3_stored["nav"] == 99 and F(p3_stored["total_fee"]) == 0
              and p3_stored == p3_receipt,
              "原期回执可查询且与首次回执一致（改报被拒后原账照旧）")

    finally:
        server.should_exit = True
        time.sleep(0.3)

    print("\n" + "=" * 78)
    print(f"检查项 {CHECKS} 个，失败 {len(FAILURES)} 个")
    if FAILURES:
        for f in FAILURES:
            print("  - " + f)
        print("LATE CHAIN CHECK FAILED")
        return 1
    print("LATE CHAIN CHECK OK：指定申赎链路全部断言通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
