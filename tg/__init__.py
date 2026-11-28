"""Telegram 接口模块（C 独占）。

包含：
  client.py       Bot API 客户端（JSON / multipart、错误分类、429 退避）
  multipart.py    手写 multipart/form-data 组装（按块读文件，不整块进内存）
  gateway.py      接收方向：webhook 接收端 + 幂等去重 + /wake
  setup_webhook.py  setWebhook / deleteWebhook / getWebhookInfo / long polling
  selftest.py     不联网、不烧钱的自测入口
"""
