#!/bin/sh
# casdoor-backup.sh —— 把 Casdoor 的库（用户 / 组 / 邀请码 / 应用配置）dump 一份（ADR-068）
#
# 为什么单独一个 timer，而不是加进 `deploy/backup.timer`（那套跑在 math-drill 用户下）：
#   Casdoor 的库在 **PG 容器 kaoyan-vocab-db** 里，备份它要能进那个容器（= root 权限）。
#   把 root 的通道塞进 math-drill 用户的脚本 = 把整台机器的 root 送给一个业务账号。
#   所以这里独立成 **root-only** 的 unit，两套备份各自跑各自的权限。
#
# 不读任何口令：容器里的 `local`（unix socket）是 trust，`casdoor_app` 又正好是 `casdoor`
# 库的 owner ⇒ `pg_dump` 不需要密码，也就没有"口令进 argv"的问题。
#
# 落点 `/var/backups/casdoor/`（0700），文件 0600，保留最近 7 份。
set -eu
umask 077

DEST=/var/backups/casdoor
KEEP=7
TS=$(date +%Y%m%d-%H%M%S)
OUT="$DEST/casdoor-$TS.sql.gz"

mkdir -p "$DEST"
chmod 700 "$DEST"

docker exec kaoyan-vocab-db pg_dump -U casdoor_app -d casdoor \
  | gzip -9 > "$OUT"

# 失败要吵：空文件 / gzip 解不开都算失败（否则"每天都在跑，只是每份都是空的"）
test -s "$OUT"
gzip -t "$OUT"
chmod 600 "$OUT"

# 只留最近 KEEP 份（`ls -1t` 按时间倒序）
ls -1t "$DEST"/casdoor-*.sql.gz 2>/dev/null | tail -n +$((KEEP + 1)) | while read -r f; do
  rm -f -- "$f"
done

echo "casdoor-backup ok: $OUT ($(stat -c %s "$OUT") bytes)"
