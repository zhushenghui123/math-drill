#!/usr/bin/env bash
# scripts/prepush_check.sh —— 推送前门禁（规格：docs/GIT_WORKFLOW.md §4 / ADR-060）
#
# 这个脚本只做**一件事**：把「推之前该查什么」从人的记忆变成一条命令。
# 它**不** add / commit / push / reset —— 一次写操作都不做，只读 + 起临时副本跑测试。
#
# 用法：
#     scripts/prepush_check.sh            # 全量（含教练 pytest / 前端 / 契约对拍 / 离线评测）
#     scripts/prepush_check.sh --quick    # 只跑：refcheck + 研数 unittest + 四类扫描 + 插件测试
#
# 退出码：0 = 全过；1 = 有门禁红（逐条打印在末尾「红榜」）。
#
# 三条设计依据（都不是风格问题）：
#   ① **K3 · 跑暂存区快照，不跑工作树**：把 index 导出到临时目录再跑测试。
#      事故依据：`bridge/api.py` 曾只暂存半个 hunk，工作区全绿而**快照缺 MAX_BODY_BYTES**
#      ⇒ 所有 POST NameError → 500。
#   ② **扫描跑在 --cached**：只有进得了这次提交的东西才需要查。
#   ③ **fail-closed**：读不到 blob / 脚本缺件 ⇒ 直接算红，不许静默跳过。

set -uo pipefail

ROOT="$(git rev-parse --show-toplevel 2>/dev/null)" || { echo "❌ 不在 git 仓库里"; exit 2; }
cd "$ROOT"

QUICK=0
for arg in "$@"; do
  case "$arg" in
    --quick) QUICK=1 ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "未知参数：$arg（只认 --quick / --help）"; exit 2 ;;
  esac
done

PY="$ROOT/.venv/bin/python"
[ -x "$PY" ] || { echo "❌ 缺 .venv/bin/python —— 先 uv sync --frozen --no-dev"; exit 2; }

RED=()          # 红榜（每条一句）
red() { RED+=("$1"); echo "❌ $1"; }
ok()  { echo "✅ $1"; }

# ──────────────────────────────────────────────────────────── 1. 快照自述
echo "═══ 1. 快照 ═══"
git log --oneline -1
STAGED=$(git diff --cached --name-only | wc -l | tr -d ' ')
DIRTY=$(git diff --name-only | wc -l | tr -d ' ')
AHEAD=$(git rev-list --count origin/master..HEAD 2>/dev/null || echo "?")
BEHIND=$(git rev-list --count HEAD..origin/master 2>/dev/null || echo "?")
B_BACK=$(git rev-list --count backup/master..HEAD 2>/dev/null || echo "?")
echo "暂存 $STAGED 个文件 · 未暂存改动 $DIRTY 个文件 · 领先 origin $AHEAD · 落后 origin $BEHIND · backup 落后 $B_BACK"
[ "$DIRTY" -gt 0 ] && echo "⚠️ 未暂存改动非空 —— 下面的测试跑的是**暂存区快照**（K3），不是工作树。"
[ "$BEHIND" != "0" ] && echo "⚠️ 落后 origin $BEHIND 条 —— 推之前先看是谁推的（behind≠0 时禁止裸推）。"

# ────────────────────────────────────────────────────────── 2. 四类扫描（--cached）
echo
echo "═══ 2. 四类扫描（暂存区）═══"

# ① 凭据形状（grep 零命中返回 1 ⇒ 必须 || true 包住，否则 set -e 会把它当失败）
SECRET=$(git diff --cached -U0 | grep -nIE 'sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|BEGIN (RSA|OPENSSH) PRIVATE KEY|Bearer [A-Za-z0-9._-]{20,}' || true)
if [ -n "$SECRET" ]; then red "① 凭据形状命中（行号见下，**不许回显内容**）"; echo "$SECRET" | cut -c1-60 | head -5; else ok "① 凭据形状：0 命中"; fi

# ② 大文件（按 blob 字节数：A 判总大小 / M 判净增；--no-abbrev 必加，否则 7 位短 sha 会让 cat-file 报错）
BIG=$(git diff --cached --diff-filter=AM --no-abbrev --raw -z | awk -v RS='\0' 'NR%2==1{old=$3; new=$4} NR%2==0{print old "\t" new "\t" $0}' |
while IFS=$'\t' read -r o n path; do
  [ -z "$path" ] && continue
  ns=$(git cat-file -s "$n") || { echo "GATE-FAIL:读不到 blob $n ($path)"; exit 1; }
  if [ "${o:0:4}" = "0000" ]; then os=0; else os=$(git cat-file -s "$o") || { echo "GATE-FAIL:读不到 blob $o ($path)"; exit 1; }; fi
  [ $((ns - os)) -gt 204800 ] && printf '超线 %+d B\t%s\n' "$((ns - os))" "$path"
done)
if echo "$BIG" | grep -q "GATE-FAIL"; then red "② 大文件门：$(echo "$BIG" | grep GATE-FAIL | head -1)"; elif [ -n "$BIG" ]; then red "② 大文件门超线（须在更新单里逐条解释）"; echo "$BIG"; else ok "② 大文件门：无超线（阈值 204800 B，A 判总大小 / M 判净增）"; fi

# ③ 语料 / 运行时数据 / 产物
ART=$(git diff --cached --name-only | grep -E '^(data|references)/|\.(db|db-wal|db-shm|sqlite)$|node_modules/|frontend/dist/' || true)
if [ -n "$ART" ]; then red "③ 语料/产物被暂存"; echo "$ART" | head -10; else ok "③ 语料/产物：0 命中"; fi

# ④ 敏感文件名 + 公网 IP
SENS=$(git diff --cached --name-only | grep -E '(^|/)\.env|\.(pem|key|token)$|credential' || true)
IPS=$(git diff --cached -U0 | grep -nE '\b([0-9]{1,3}\.){3}[0-9]{1,3}\b' | grep -vE '\b(127\.0\.0\.1|0\.0\.0\.0|169\.254|10\.|192\.168\.|172\.(1[6-9]|2[0-9]|3[01])\.)' || true)
if [ -n "$SENS" ]; then red "④a 敏感文件名被暂存"; echo "$SENS" | head -5; else ok "④a 敏感文件名：0 命中"; fi
if [ -n "$IPS" ]; then red "④b 公网 IP 形状命中（行号见下，**不许回显内容**）"; echo "$IPS" | cut -c1-60 | head -5; else ok "④b 公网 IP（工作树）：0 命中"; fi

# ────────────────────────────────────────────── 3. K3 · 把暂存区导出成临时副本再跑测试
echo
echo "═══ 3. 门禁（跑在**暂存区快照**上，不跑工作树）═══"
TMP=$(mktemp -d "${TMPDIR:-/tmp}/md-prepush-XXXXXX")
cleanup() { rm -rf "$TMP"; }
trap cleanup EXIT

git checkout-index -a --prefix="$TMP/" || { echo "❌ checkout-index 失败（暂存区导出不了）"; exit 1; }
# 副本里没有（也不该有）被 gitignore 的目录：链回真身，测试才跑得起来
# ⚠️ `dsh/math-drill-plugin/node_modules` 必须单独列 —— 插件有**自己的** node_modules
#    （由 `tools/link-dsh-deps.mjs` 建，见 ADR-015/v2.16），漏了就是"33 条全红"。
for p in .venv frontend/node_modules frontend/dist dsh/math-drill-plugin/node_modules data references; do
  [ -e "$ROOT/$p" ] && ln -s "$ROOT/$p" "$TMP/$p"
done
echo "副本：$TMP（$STAGED 个暂存文件 + 5 个 ignore 面软链）"

run_gate() {  # run_gate <名字> <命令字符串>
  local name="$1" cmd="$2"
  local log="$TMP/.gate.log"
  if ( cd "$TMP" && eval "$cmd" >"$log" 2>&1 ); then
    ok "$name"
  else
    red "$name"
    echo "---- 尾输出（$name）----"; tail -12 "$log"; echo "----"
  fi
}

run_gate "refcheck（C1–C4）"            "'$PY' scripts/refcheck.py"
run_gate "研数域 unittest（discover）"  "'$PY' -m unittest discover -s tests -q"
run_gate "DSH 插件 node --test"         "cd dsh/math-drill-plugin && node --test tests/*.test.mjs"

if [ "$QUICK" -eq 1 ]; then
  echo "（--quick：跳过 教练 pytest / 契约对拍 / 离线评测 / 前端 三项）"
else
  run_gate "教练域 pytest（testpaths=tests/coach）" "'$PY' -m pytest -q"
  run_gate "黑盒契约对拍（--strict-new）"            "'$PY' tests/contract_diff.py --target '$PY -m bridge.api' --strict-new"
  run_gate "离线评测（deterministic 30）"            "'$PY' -m coach.evals.runner --mode deterministic"
  run_gate "前端 typecheck"                          "cd frontend && npx tsc --noEmit"
  run_gate "前端 vitest"                             "cd frontend && npx vitest run"
  run_gate "前端 build（默认开关）"                   "cd frontend && npm run build"
  run_gate "前端 build（VITE_COACH_ENABLED=1）"       "cd frontend && VITE_COACH_ENABLED=1 npm run build"
fi

# ──────────────────────────────────────────────────────────── 4. 收口
echo
echo "═══ 4. 红榜 / 提示 ═══"
if [ "${#RED[@]}" -eq 0 ]; then
  echo "🎉 全绿：四类扫描 0 命中 + 上列门禁全过。"
else
  echo "有 ${#RED[@]} 条红："
  for r in "${RED[@]}"; do echo "  · $r"; done
fi
echo
echo "提醒：backup 落后 $B_BACK 条（本地 ref 只读查）—— 推送按 GIT_WORKFLOW §5：先 backup 后 origin；"
echo "      git push backup master        # 回滚锚点，先做"
echo "      git push origin master        # 再推 GitHub（推完 ls-remote origin master == HEAD 才算成）"
echo "提醒：本脚本**不推**任何东西，也不改任何文件。"
[ "${#RED[@]}" -eq 0 ] || exit 1
