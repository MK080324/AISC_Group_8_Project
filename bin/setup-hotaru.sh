#!/bin/bash
# 在 hotaru 上：起 runtime + 设 webhook
#
# 用法（在 Mac 上执行）：
#   bash ~/innovative/aisc/bin/setup-hotaru.sh
#
# 规矩：runtime 手动起，不进 launchd。它会一直跑到机器重启为止。
set -euo pipefail

MINI=hotaru
DIR='$HOME/innovative/aisc'   # expanded by the remote shell
PORT=8788

echo "=============================================="
echo " 第 1 步：起 runtime"
echo "=============================================="

# 先看看是不是已经在跑了
if ssh "$MINI" "curl -s -o /dev/null -w '%{http_code}' --max-time 3 http://127.0.0.1:$PORT/healthz" 2>/dev/null | grep -q 200; then
  echo "已经在跑了，跳过。"
else
  ssh "$MINI" "cd $DIR && mkdir -p logs && (nohup /usr/local/bin/python3 run.py > logs/服务.log 2>&1 &)"
  sleep 4
fi

echo "--- 服务日志 ---"
ssh "$MINI" "tail -15 $DIR/logs/服务.log"

echo "--- 探活 ---"
ssh "$MINI" "curl -s --max-time 5 http://127.0.0.1:$PORT/healthz"
echo

echo
echo "=============================================="
echo " 第 2 步：设 webhook"
echo "=============================================="

# secret 用 openssl 现生成，不落盘到任何文件（只在这一次调用里用）
SECRET=$(openssl rand -base64 24 | tr -d '/+=' | cut -c1-32)

ssh "$MINI" "cd $DIR && AISC_WEBHOOK_URL='https://tgtest.gagamin.com/tg/webhook' \
  AISC_WEBHOOK_SECRET='$SECRET' \
  /usr/local/bin/python3 tg/setup_webhook.py"

echo
echo "=============================================="
echo " 验证"
echo "=============================================="

echo "--- 从公网打过去（走 gw 的 Caddy）---"
curl -s -o /dev/null -w 'https://tgtest.gagamin.com/healthz -> HTTP %{http_code}\n' --max-time 10 \
  https://tgtest.gagamin.com/healthz

echo
echo "下一步：在 Telegram 里给 bot 发一句话。"
