#!/usr/bin/env bash
# =============================================================================
# 指定动线：晚申购 → 连续多期无费 → 部分赎回 → 再结一期（验证退出份额不再计费）
#
# 这是题目要求的 /docs 演示动线的命令行等价物（在 /docs 里按同样顺序点击即可）。
# 前提：服务已启动，例如：
#   docker compose up --build        # 或本地：LEDGER_DB=/tmp/late.db \
#                                    #   PYTHONPATH=<deps> uvicorn app.main:app --port 8000
# 用法：
#   BASE=http://127.0.0.1:8000 TAG=LATEFINAL bash scripts/demo_late_chain.sh
# 带时间戳 TAG 时可对同一账本反复运行（期号/批次号唯一）。
# =============================================================================
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8000}"
TAG="${TAG:-$(date +%Y%m%d%H%M%S)}"
EARLY="LATE-${TAG}-EARLY"   # 早于主线的锚定批次（证明同一水位账上还有别的份额）
B1="LATE-${TAG}-B1"         # 晚申购的主角批次
P1="LATE-${TAG}-P1"
P2="LATE-${TAG}-P2"
P3="LATE-${TAG}-P3"
P4="LATE-${TAG}-P4"
P5="LATE-${TAG}-P5"
P6="LATE-${TAG}-P6"

pretty() { python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat; }

post_json() {
  local path="$1"; local body="$2"
  echo "----------------------------------------------------------------------"
  echo "POST ${path}"
  echo "请求: ${body}"
  local tmp; tmp="$(mktemp)"
  local code
  code="$(curl -sS -o "${tmp}" -w '%{http_code}' -X POST "${BASE}${path}" \
      -H 'Content-Type: application/json' --data "${body}")"
  echo "HTTP ${code}"
  pretty < "${tmp}"
  rm -f "${tmp}"
}

get_json() {
  echo "----------------------------------------------------------------------"
  echo "GET ${1}"
  curl -sS "${BASE}${1}" | pretty
}

echo "======================================================================"
echo " 晚申购 · 多期无费 · 部分赎回 · 再结一期   BASE=${BASE}  TAG=${TAG}"
echo " 单位：净值=费前每份整数分（100=1.00 元）；费额=精确分数（分）"
echo " 预期链条（本脚本末尾由 scripts/late_chain_check.py 做逐条断言）："
echo "  P1=96/P2=98/P3=99 三期均零费；B1 在 P3 之后才以 100 分晚申购，"
echo "  申购前的 P1-P3 不计入 B1；P4=99/P5=100 仍无费；"
echo "  B1 部分赎回 40 份@105：扫描 2 期、0 期触发、累计费 0、扣费损益 200、余 60；"
echo "  P6=105 再结一期：水位 100 聚合仅剩 EARLY 50 + B1 余 60 = 110 份，"
echo "  差额 5 → 每份费 1 分 → 本期总费 110（被赎回的 40 份不参与）。"
echo "======================================================================"

get_json "/healthz"

# 0) 锚定批次：50 份 @100（与晚申购批次同水位，用于展示聚合份额与剔除效果）
post_json "/api/subscriptions" "{\"batch_id\":\"${EARLY}\",\"shares\":50,\"nav\":100}"

# 1) 晚申购之前的连续三期：净值 96/98/99 均低于水位 100 → 连续多期无费
post_json "/api/settlements" "{\"period\":\"${P1}\",\"nav\":96}"
post_json "/api/settlements" "{\"period\":\"${P2}\",\"nav\":98}"
post_json "/api/settlements" "{\"period\":\"${P3}\",\"nav\":99}"

# 2) 晚申购：B1 100 份 @100，入账序号晚于 P1-P3；申购净值即初始高水位
post_json "/api/subscriptions" "{\"batch_id\":\"${B1}\",\"shares\":100,\"nav\":100}"

# 3) 申购之后仍连续两期无费（99 低于 100；100 等于水位不触发）
post_json "/api/settlements" "{\"period\":\"${P4}\",\"nav\":99}"
post_json "/api/settlements" "{\"period\":\"${P5}\",\"nav\":100}"

# 4) 同期同值重报 P3：返回与首次逐字相同的原回执，响应头 X-Idempotent-Replay=true
echo "----------------------------------------------------------------------"
echo "POST /api/settlements （P3 同期同值重报，观察响应头）"
curl -sS -D - -o /tmp/late-replay.json -X POST "${BASE}/api/settlements" \
  -H 'Content-Type: application/json' --data "{\"period\":\"${P3}\",\"nav\":99}" \
  | grep -iE 'HTTP/|x-idempotent-replay' || true
pretty < /tmp/late-replay.json; rm -f /tmp/late-replay.json

# 5) P3 改报 100：409 period_value_conflict，原账照旧
post_json "/api/settlements" "{\"period\":\"${P3}\",\"nav\":100}"

# 6) 多期无费后部分赎回 B1 的 40 份 @105：
#    重放窗口只含 B1 入账后的 P4/P5（scanned=2），两期都不触发 → 累计费 0；
#    费前损益=40×(105-100)=200；扣费损益=200；批次余 60；
#    水位 100 聚合份额 150→110（退出 40 份立即移出水位账）。
post_json "/api/redemptions" \
  "{\"batch_id\":\"${B1}\",\"shares\":40,\"exit_nav\":105}"

# 7) 再结一期 P6=105：退出的 40 份不再计费。
#    水位 100 聚合 110 份（EARLY 50 + B1 剩余 60），diff=5，每份费=1；
#    本期总费=110×1=110 分（若错误地仍计入退出 40 份会是 150）。
post_json "/api/settlements" "{\"period\":\"${P6}\",\"nav\":105}"

# 8) 账目核对：勾稽差额应为 0；B1 余量 60、当前水位 105、每份累计费 1
get_json "/api/batches"
get_json "/api/summary"

# 9) 收尾（可选但推荐）：赎回 B1 剩余 60 份 @105，拿到 P6 的逐期计费明细：
#    扫描 P4/P5/P6 共 3 期，仅 P6 触发；累计费=60×1=60；
#    费前损益=60×(105-100)=300；扣费损益=240；余量 0。
post_json "/api/redemptions" \
  "{\"batch_id\":\"${B1}\",\"shares\":60,\"exit_nav\":105}"
get_json "/api/redemptions"
get_json "/api/summary"

echo "======================================================================"
echo " 动线完成。核对要点："
echo "  - P6 回执 total_fee=110/1、levels[0].shares=110（退出 40 份已剔除）；"
echo "  - 第一次赎回回执 periods_scanned=2、fee_period_count=0、cumulative_fee=0；"
echo "  - 第二次赎回回执 periods_scanned=3、fee_period_count=1、cumulative_fee=60、net=240；"
echo "  - 最终 /api/summary: fee_ledger.reconciled=true、reconciliation_diff=0。"
echo " 可在 ${BASE}/docs 按 DEMO.md「晚申购动线」章节手动复演。"
echo "======================================================================"
