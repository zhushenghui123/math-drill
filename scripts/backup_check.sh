#!/bin/sh
# scripts/backup_check.sh —— 在线备份 + integrity_check → /var/backups/math-drill
#
# 由 deploy/backup.timer → deploy/backup.service 触发（ARCHITECTURE §12.3）。
# 失败处理：退出码非 0 即写日志（**不做告警推送**——决策人明确不要推送类功能）。
#
# 为什么用 `python3 -c` 而不是 `sqlite3` 命令行：**目标主机上没有装 sqlite3 CLI**
# （2026-09-17 实测），而 Python 标准库自带 sqlite3 且它就在机器上（服务端零依赖的前提）。
# `Connection.backup()` 就是官方的在线备份 API —— 不是自己造轮子。
set -eu
# 落盘权限（2026-12-20 修，同 deploy/backup.service 的 `UMask=0027`）：
# 备份是**整库**（对话 + 做题记录），默认 umask 022 会生成 0644 = 同机任何本地用户可读。
# 两层都写：单元层给 systemd 跑时用，这里给手动执行（`sudo scripts/backup_check.sh`）时用。
umask 027

DATA_DIR="${MATH_DRILL_DATA_DIR:-/var/lib/math-drill}"
BACKUP_DIR="${MATH_DRILL_BACKUP_DIR:-/var/backups/math-drill}"
KEEP="${MATH_DRILL_BACKUP_KEEP:-7}"
DB="$DATA_DIR/math-drill.db"

if [ ! -f "$DB" ]; then
    echo "backup_check: 找不到数据库 $DB" >&2
    exit 1
fi

mkdir -p "$BACKUP_DIR"
chmod 0750 "$BACKUP_DIR" 2>/dev/null || true   # 目录本身也别 world-readable（已存在时也收一次）
STAMP=$(date +%Y%m%d-%H%M%S)
TARGET="$BACKUP_DIR/math-drill-$STAMP.db"

python3 -c '
import sqlite3, sys
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
dst = sqlite3.connect(dst_path)
with dst:
    src.backup(dst)
check = dst.execute("PRAGMA integrity_check").fetchone()[0]
dst.close(); src.close()
if check != "ok":
    print(f"backup_check: integrity_check 失败：{check}", file=sys.stderr)
    sys.exit(1)
' "$DB" "$TARGET"

# 教练库（ADR-061：与研数库**同一个 data_dir、同一套备份口径**）也要备。
# ⚠️ 单进程合流后教练的历史对话就住 `coach.db` —— 少了这一步，它**完全在备份面之外**
#    （2026-12-17 复核 P1：§12.3 承诺"备份与权限同一套"，脚本却只认 math-drill.db）。
#    同一个 STAMP ⇒ 与研数库同一时刻；下面轮转按同一个 KEEP_STAMPS 一起留/删。
COACH_DB="$DATA_DIR/coach.db"
COACH_TARGET=""
if [ -f "$COACH_DB" ]; then
    COACH_TARGET="$BACKUP_DIR/coach-$STAMP.db"
    python3 -c '
import sqlite3, sys
src_path, dst_path = sys.argv[1], sys.argv[2]
src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
dst = sqlite3.connect(dst_path)
with dst:
    src.backup(dst)
check = dst.execute("PRAGMA integrity_check").fetchone()[0]
dst.close(); src.close()
if check != "ok":
    print(f"backup_check: coach.db integrity_check 失败：{check}", file=sys.stderr)
    sys.exit(1)
' "$COACH_DB" "$COACH_TARGET"
fi

# 用户**进度面**也要备（`blob*.json`：卡片 / 打卡 / 每日练 / 成就 / 设置 / 自定义题）——
# 它们和库在同一个数据目录里，却是**最不可再生**的那部分；旧脚本只备 `.db`，
# 等于把用户的学习史排除在备份面之外（复核报告 缺陷-06）。同一 STAMP ⇒ 与库同一时刻。
for SRC in "$DATA_DIR"/blob*.json; do
    [ -f "$SRC" ] || continue
    BASE=$(basename "$SRC" .json)
    # ⚠️ **不用 `cp -p`**：保留源 mtime 会让"按 mtime 轮转"把配对拆散
    # （源文件可能几天没改过，而它的 STAMP 是今天 —— 复核报告 缺陷-06 的旁支实测）。
    cp "$SRC" "$BACKUP_DIR/$BASE-$STAMP.json"
done

# 轮转：**按文件名里的 STAMP 倒序**保留最近 $KEEP **组**，且库与 blob **成对**留/删。
# 为什么不用 `ls -1t`（按 mtime）：`cp -p` 保留源 mtime 时，blob 的 mtime 是"内容时间"、
# 而库的是"备份时间"；mtime 相同时 GNU `ls -1t` 按**名字升序** ⇒ 会删掉名字最新的那个，
# 把同一 STAMP 的配对拆散（复核报告 缺陷-06 旁支，三个对照实验实测）。
KEEP_STAMPS=$(ls -1 "$BACKUP_DIR"/math-drill-*.db 2>/dev/null \
    | sed 's/.*math-drill-//; s/\.db$//' | sort -r | head -n "$KEEP")
for DB in "$BACKUP_DIR"/math-drill-*.db; do
    [ -f "$DB" ] || continue
    S=$(basename "$DB" .db); S=${S#math-drill-}
    case " $(echo $KEEP_STAMPS) " in
        *" $S "*) ;;                      # 在保留集里
        # 连它的 SQLite 边车文件一起清（`-wal`/`-shm` 不匹配上面的 glob，
        # 不删就会在备份目录里越积越多 —— 与"孤儿 blob"同一类残渣）
        *) rm -f "$DB" "$DB-wal" "$DB-shm" ;;
    esac
done
for CDB in "$BACKUP_DIR"/coach-*.db; do
    [ -f "$CDB" ] || continue
    S=$(basename "$CDB" .db); S=${S#coach-}
    case " $(echo $KEEP_STAMPS) " in
        *" $S "*) ;;
        *) rm -f "$CDB" "$CDB-wal" "$CDB-shm" ;;
    esac
done
for BLOB in "$BACKUP_DIR"/blob-*.json; do
    [ -f "$BLOB" ] || continue
    # STAMP 形态是 `YYYYmmdd-HHMMSS`（**自带一个连字符**）⇒ 不能按 `##*-` 切，
    # 要按模式提（`blob-<STAMP>.json` 与 `blob-<user>-<STAMP>.json` 都适用）。
    S=$(basename "$BLOB" .json | sed -n 's/.*\([0-9]\{8\}-[0-9]\{6\}\).*/\1/p')
    [ -n "$S" ] || continue
    case " $(echo $KEEP_STAMPS) " in
        *" $S "*) ;;
        *) rm -f "$BLOB" ;;                # 孤儿 blob（对应库已不在保留集）也一并清
    esac
done

echo "backup_check: ok → $TARGET${COACH_TARGET:+ + $COACH_TARGET}（含 blob*.json；各保留最近 $KEEP 份）"
