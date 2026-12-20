#!/bin/bash
# retire-authelia.sh —— 清退旧 IdP（Authelia）的**幂等**脚本（ADR-067 / ADR-070）
#
# ⚠️⚠️ **只在"新 IdP 已稳定运行 ≥24h 且真人浏览器验证通过"之后跑**。
#      这是**破坏性**操作：它会归档并删掉 /root/authelia 与两个容器。
#      （不跑它就只是占着约 5 MiB 内存 + 一份目录；不跑没有风险。）
#
# 它做四件事，顺序不能换：
#   ① 把 /root/authelia 打包成 0600 的归档（**先归档再删**，不可逆的只有删这一步）；
#   ② docker rm authelia（旧 forward_auth 上游，已经在 Caddy 里退役）；
#   ③ 确认 oauth2-proxy 的会话后端**不是** authelia-redis 之后，才删 authelia-redis；
#   ④ 明确**不碰**：sso-redis / casdoor / kaoyan-vocab-db / couchdb-for-ols / caddy-for-ols。
#
# 幂等：跑第二遍时找不到的容器/目录会被跳过，不报错。
set -euo pipefail

TS=$(date +%Y%m%d-%H%M%S)
ARCHIVE_DIR=${ARCHIVE_DIR:-/root}
KEEP_IF_SESSION_STORE=${KEEP_IF_SESSION_STORE:-1}

say() { printf '%s\n' "$*"; }

# ---------- 前置检查：Caddy 里不许再有指向 Authelia 的 forward_auth ----------
if grep -Rqs "127.0.0.1:9091" /root/obsidian-livesync/Caddyfile; then
  say "✗ Caddyfile 里还有 127.0.0.1:9091（Authelia）的 forward_auth —— 先切干净再退役。"
  exit 1
fi
say "✓ Caddyfile 已无 127.0.0.1:9091"

# ---------- ① 归档 /root/authelia ----------
if [ -d /root/authelia ]; then
  ARCHIVE="$ARCHIVE_DIR/authelia-archive-$TS.tar.gz"
  umask 077
  tar -czf "$ARCHIVE" -C /root authelia
  chmod 600 "$ARCHIVE"
  say "✓ 归档：$ARCHIVE（$(du -h "$ARCHIVE" | cut -f1)）"
else
  say "· /root/authelia 不存在（已清过），跳过归档"
fi

# ---------- ② 删 authelia 容器 ----------
if docker ps -a --format '{{.Names}}' | grep -qx authelia; then
  docker rm -f authelia >/dev/null
  say "✓ 已删容器 authelia"
else
  say "· 没有 authelia 容器，跳过"
fi

# ---------- ③ authelia-redis：先确认会话不在它上面 ----------
if docker ps -a --format '{{.Names}}' | grep -qx authelia-redis; then
  # 会话后端必须是 sso-redis（:6380）。判据是 **oauth2-proxy 容器里真实的 env**
  # （实测：这个容器的配置全走 `OAUTH2_PROXY_*` 环境变量，`.Args` 是空的 —— 我第一版
  #  查 `.Args` 查不到东西，那会一路走到"保留 authelia-redis"的分支，永远清不掉）。
  if docker inspect oauth2-proxy --format '{{range .Config.Env}}{{println .}}{{end}}' 2>/dev/null \
      | grep -q "OAUTH2_PROXY_REDIS_CONNECTION_URL=redis://127.0.0.1:6380"; then
    docker rm -f authelia-redis >/dev/null
    say "✓ oauth2-proxy 的会话在 sso-redis（:6380）⇒ 已删容器 authelia-redis"
  else
    say "⚠️ oauth2-proxy 的会话后端不是 sso-redis:6380 —— **保留** authelia-redis 不动，请人工确认。"
    if [ "$KEEP_IF_SESSION_STORE" != "1" ]; then
      say "✗ KEEP_IF_SESSION_STORE 被关掉了，但会话后端没确认 —— 仍然保留。"
    fi
  fi
else
  say "· 没有 authelia-redis 容器，跳过"
fi

# ---------- ④ 清掉 /root/authelia（归档已落盘）----------
if [ -d /root/authelia ] && [ -f "$ARCHIVE_DIR/authelia-archive-$TS.tar.gz" ]; then
  rm -rf /root/authelia
  say "✓ 已删 /root/authelia（归档在 $ARCHIVE_DIR）"
fi

# ---------- 收尾：报一遍"该活的还活着" ----------
say "--- 仍然必须在的容器 / 服务："
for c in caddy-for-ols oauth2-proxy sso-redis kaoyan-vocab-db couchdb-for-ols; do
  printf '· %s: %s\n' "$c" "$(docker ps --format '{{.Names}}' | grep -qx "$c" && echo running || echo MISSING)"
done
printf '· casdoor.service: %s\n' "$(systemctl is-active casdoor || true)"
printf '· math-drill.service: %s\n' "$(systemctl is-active math-drill || true)"
say "回滚：docker 层面已不可回滚（这是它的本意）——恢复请从归档解 /root/authelia 并按 deploy/sso/README.md 重建容器。"
