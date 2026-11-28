#!/bin/bash
# deploy.sh —— 把 AISC runtime 从 MacBook 部署到 hotaru。
#
#   ./deploy.sh --dry-run   只说要做什么，不动
#   ./deploy.sh             真部署
#
# 规矩（来自「要往MacMini装东西了看我.txt」）：
#   hotaru 上不下载任何东西。依赖全部在 MacBook 上备好再传。
#   本项目只用 Python 标准库 → 没有依赖要装，这是它最大的好处。
set -euo pipefail

MINI=hotaru
SRC="$HOME/innovative/aisc"
DST='$HOME/innovative/aisc'   # expanded by the remote shell on hotaru
DRY=""
[ "${1:-}" = "--dry-run" ] && DRY=1
say() { echo "[部署] $*"; }

# 不传：state/（运行数据）、tmp/、logs/、config.json（凭据）、__pycache__、.pyc
# config.json 里有 bot token / 模型 key，绝不随代码走；hotaru 上那份保持原样。
EXCLUDE=(--exclude 'state/*' --exclude 'tmp/*' --exclude 'config.json'
         --exclude 'logs/*' --exclude 'eval/logs/*'
         --exclude '__pycache__' --exclude '*.pyc' --exclude '.DS_Store')

[ -f "$SRC/runtime/server.py" ] || { echo "代码不全，runtime/server.py 不存在" >&2; exit 1; }
cd "$SRC"

say "源 $SRC"
say "目标 $MINI:$DST"

if [ -n "$DRY" ]; then
  say "演练结束，什么都没动"
  exit 0
fi

# 1. 传代码（排除运行数据和缓存）
COPYFILE_DISABLE=1 tar -cf - "${EXCLUDE[@]}" . | ssh -o BatchMode=yes "$MINI" "set -e
  mkdir -p $DST
  cd $DST
  find . -type f -exec chmod u+w {} + 2>/dev/null || true
  tar -xf - --exclude '__pycache__' --exclude '*.pyc'"

# 2. 知识库数据源：hotaru 上有没有
say "检查 hotaru 上的知识库数据源"
ssh -o BatchMode=yes "$MINI" "ls -d $DST/../email_dataset 2>/dev/null || echo MISSING"

# 3. 重启服务
if ssh -o BatchMode=yes "$MINI" 'launchctl print gui/$(id -u)/com.mk.aisc >/dev/null 2>&1'; then
  ssh -o BatchMode=yes "$MINI" 'launchctl kickstart -k gui/$(id -u)/com.mk.aisc'
  say "已重启"
else
  say "服务还没装进 launchd，代码已就位（安装见 launchd 说明）"
fi

# 4. 健康检查（从 hotaru 本机查；MacBook 没有到 10.80.0.2 的路由）
sleep 3
CODE=$(ssh -o BatchMode=yes "$MINI" "curl -s -o /dev/null -w '%{http_code}' --max-time 5 http://127.0.0.1:8788/healthz" || true)
case "$CODE" in
  200) say "✓ 服务在应答" ;;
  *)   say "✗ 没应答（HTTP ${CODE:-无}），看日志：ssh $MINI 'tail -30 ~/innovative/aisc/logs/服务.log'" ;;
esac
