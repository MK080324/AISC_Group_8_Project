# Telegram 接口（C 模块）

> 只管 Telegram 收发两件事。模型、知识库、runtime 都不归这里。
> 纯 Python 标准库，**目标机 Python 3.9.6 上跑**（hotaru 上是 `/usr/bin/python3`）。
> 参考：Telegram 官方 Bot API 10.3（2026-08-24），本文所有字段名和错误语义都出自官方 .md 页。

---

## 1. 模块清单

| 文件 | 职责 |
|---|---|
| `tg/client.py` | Bot API 客户端。JSON 调用 + multipart 上传、错误分类、429 退避重试、token 脱敏 |
| `tg/multipart.py` | 手写 multipart/form-data 组装。boundary 自造，文件按块读（不整个进内存） |
| `tg/gateway.py` | **接收方向**。webhook 接收端、Update 解析、幂等去重、`/wake`、独立跑法 |
| `tg/setup_webhook.py` | `setWebhook` / `deleteWebhook` / `getWebhookInfo` / long polling |
| `tg/selftest.py` | 不联网、不烧钱的自测（33 项） |
| `tg/mock_webhook_demo.py` | mock webhook 全流程演示（假 Telegram API + 真 HTTP 打自己的 gateway） |
| `tools/tg_call.py` | 工具函数。`tg_call(chat_id, text, file_path, caption) -> str` |

---

## 2. 配置项

| 环境变量 | 说明 | 默认 | 必填 |
|---|---|---|---|
| `AISC_TG_BOT_TOKEN` | bot token。**优先读这个** | 无 | 是 |
| `TELEGRAM_BOT_TOKEN` | 备用名，上面为空才读这个 | 无 | 是 |
| `TELEGRAM_DEFAULT_CHAT_ID` | 默认 chat_id（`/wake` 没给 chat 时用） | 无 | 否 |
| `AISC_WEBHOOK_URL` | webhook 地址，如 `https://tgtest.gagamin.com/tg/webhook` | 无 | 设 webhook 时必填 |
| `AISC_WEBHOOK_SECRET` | 1-256 位 `A-Za-z0-9_-`。Telegram 会在每个请求带 `X-Telegram-Bot-Api-Secret-Token` 头 | 无 | 否 |
| `AISC_PORT` | 独立跑法时 gateway 自己的监听端口 | `8788` | 否 |
| `AISC_RUNTIME_URL` | runtime 地址（forward 模式转发目标 / 调 agent 的 HTTP 兜底） | `http://127.0.0.1:8788` | 否 |
| `AISC_RUNTIME_WEBHOOK_PATH` | forward 模式的转发路径 | `/tg/webhook` | 否 |
| `AISC_RUNTIME_WAKE_PATH` | forward 模式的 wake 转发路径 | `/wake` | 否 |
| `AISC_AGENT_PATH` | 调 agent 的 HTTP 路径（没注册 handler 时的兜底） | `/agent` | 否 |
| `AISC_TG_MODE` | 独立跑法的工作模式：`forward` / `local` | `forward` | 否 |

**token 的规矩**：代码里不许出现 token。`tg/client.py` 的 `get_token()` 先读 `AISC_TG_BOT_TOKEN`，
空则读 `TELEGRAM_BOT_TOKEN`，两个都没有就抛 `TelegramError`（category=`auth`）。

**日志脱敏**：所有日志和异常信息过一遍 `mask_token()`，
`bot<token>` → `bot***`，裸 token → `***`，另外正则兜底 `123456789:AAxxxx` 这种形态。

---

## 3. 两种接法

### 3.1 接法 2（默认）：B 的 server 直接 import

B 的 `runtime/server.py` 里：

```python
import sys, threading
sys.path.insert(0, os.path.expanduser("~/innovative/aisc"))

from tg.gateway import handle_update, handle_wake

# 收到 webhook POST -> 立刻 200 -> 后台线程处理
def do_POST(self):
    update = json.loads(self.rfile.read(length))
    self.send_response(200)          # 必须立刻 200
    self.end_headers()
    threading.Thread(target=handle_update, args=(update,), daemon=True).start()
```

`handle_update(update_dict) -> str`，返回一段简短状态说明（给调用方看，不给最终用户）：

- `"已回复 chat_id=555111222：已发送文字消息（chat_id=555111222 message_id=1）。"`
- `"跳过：update_id 900001 重复投递"`
- `"忽略：非文本消息：photo"`
- `"已回 answerCallbackQuery 并忽略 callback_query"`

**agent 从哪来**（`handle_update` 要拿到回复才能回消息）：

1. 先看有没有注册过的 handler（同一个进程内直连，最省事）：
   ```python
   from tg.gateway import set_agent_handler
   set_agent_handler(lambda chat_id, text: my_agent_run(chat_id, text))
   ```
2. 没注册就走 HTTP：`POST {AISC_RUNTIME_URL}{AISC_AGENT_PATH}`，
   body `{"chat_id": ..., "text": ...}`，返回 `{"reply": "..."}`（也认 `text` / `result` 字段）。

### 3.2 接法 1（备用）：独立跑

```bash
AISC_PORT=8788 python3 tg/gateway.py
```

自己起 HTTP 服务，两种工作模式：

- `AISC_TG_MODE=forward`（默认）：收到 update **原样转发**给 runtime 的 `/tg/webhook`，
  runtime 那边负责解析、幂等、调 agent、回消息。适合「Telegram 的 webhook 要打到一个单独入口」的部署。
- `AISC_TG_MODE=local`：本进程里跑完整流程（解析 + 幂等 + 调 agent + tg_call 回消息）。本地调试用。

独立跑法暴露的端点：

| 端点 | 行为 |
|---|---|
| `POST /tg/webhook` | 立刻 200，update 丢后台线程 |
| `POST /wake` | 立刻 200，body `{"task":..., "chat_id":...}`，丢后台线程 |
| `GET /healthz` | `{"ok":true}` |

带 `AISC_WEBHOOK_SECRET` 时，校验 `X-Telegram-Bot-Api-Secret-Token` 头，不对返回 403。

---

## 4. Update 解析规则（本项目只处理文本）

Update 里**最多只有一个**内容字段（官方文档明说），所以逐字段判断，**不假定 `message` 一定存在**：

```python
if "callback_query" in update:  ...
elif "message" in update:       ...
```

| 输入 | 处理 |
|---|---|
| `message.text` 有值 | 当文本处理，取 `message.chat.id` 作 chat_id |
| `message.caption` 有值（图片/文件/视频的说明文字） | 当文本处理 |
| `message` 里是 photo / video / audio / voice / document / sticker / animation / location / contact / poll / venue 等 | **不处理**，安静忽略，不回复 |
| `callback_query` | **必须调 `answerCallbackQuery`**（官方强调：不调按钮会一直转圈），然后忽略 |
| 空 update / 其它类型（inline_query、chat_member、poll_answer…） | 忽略 |

`edited_message` / `channel_post` 也按 message 处理（有 text 就当文本）。
`message` 里没有 `chat.id` 也忽略。

---

## 5. 幂等去重

- 存 `state/tg_updates.sqlite`，表 `seen_updates(update_id INTEGER PRIMARY KEY, seen_at REAL)`。
- **用 sqlite 唯一键，不用内存集合**：webhook 可能重复投递，且 gateway 和 runtime 是不同进程，
  内存集合既不共享也不持久，重启就忘。
- `mark_update_seen(update_id)` 返回 `True`（第一次见到，要处理）/ `False`（重复，跳过）。
- sqlite 坏了不会把消息处理带崩 —— 插入失败时放行。

---

## 6. 怎么本地跑

### 6.1 poll 模式（本地调试首选）

**先删 webhook**（两者互斥，设了 webhook 就调不了 getUpdates）：

```bash
export AISC_TG_BOT_TOKEN=xxxx
python3 tg/setup_webhook.py --delete
python3 tg/setup_webhook.py --poll
```

poll 模式的要点：

- `getUpdates` 带 `offset` / `timeout=50` / `limit=100` / `allowed_updates=["message"]`。
- **offset 必须持久化**在 `state/tg_offset.json`。不持久化的话重启会重复处理或漏处理
  （官方：update 只在服务器上保留 24 小时，超时没取走就永久丢了）。
- 每次响应后按 `update_id + 1` 重算 offset，并立刻落盘。
- 跑起来前会检查 `getWebhookInfo`，发现还挂着 webhook 会警告。

### 6.2 设 webhook（生产）

```bash
export AISC_TG_BOT_TOKEN=xxxx
export AISC_WEBHOOK_URL=https://tgtest.gagamin.com/tg/webhook
export AISC_WEBHOOK_SECRET=xxxx      # 1-256 位 A-Za-z0-9_-

python3 tg/setup_webhook.py            # setWebhook + getWebhookInfo 确认
python3 tg/setup_webhook.py --info     # 只看当前状态
python3 tg/setup_webhook.py --delete   # 删（切 poll 前必须先删）
```

`setWebhook` 的参数：`url`（必填）、`secret_token`、`allowed_updates=["message"]`、
`drop_pending_updates`（`--drop-pending` 开启）。

服务器硬性要求（官方）：端口只能是 443 / 80 / 88 / 8443，TLS >= 1.2，证书 CN 必须与域名**精确**匹配，
**不支持重定向**。防火墙只放行 `149.154.160.0/20` 和 `91.108.4.0/22`。

---

## 7. 错误码处理表

`tg/client.py` 的 `classify_error(error_code, description)`：

| HTTP | Telegram description | category | 永久失败 | 处理 |
|---|---|---|---|---|
| 401 | `Unauthorized` | `auth` | 是 | token 无效/被吊销，明确报错，去 BotFather `/token` 重生成 |
| 403 | `bot can't initiate conversation with a user` | `forbidden_init` | 是 | 用户从没跟 bot 说过话，重试无用，要让用户先 opt-in |
| 403 | `bot was blocked by the user` | `forbidden_blocked` | 是 | 用户拉黑了 bot，应把 chat_id 标记失效、停止发送 |
| 400 | `chat not found` | `not_found` | 是 | chat_id 写错 / bot 不在群里 / 消息超过 24 小时，**不重试** |
| 400 | 其它（如 `message text is empty`） | `bad_request` | 是 | 不重试 |
| 429 | `Too Many Requests` | `rate_limit` | 否 | 读 `parameters.retry_after` 退避重试（指数退避 + 抖动），最多 N 次 |
| 5xx | 任意 | `server` | 否 | 退避重试 |
| — | 连接失败/超时 | `network` | 否 | 退避重试 |
| 403 | 其它 | `forbidden` | 否 | 当作可重试失败抛出 |

退避算法 `_backoff_delay(attempt, retry_after, rng)`：
`retry_after` 是 Telegram 明确要求等的秒数，**优先用它**（硬要求）；
否则用指数退避 `1.0 * 2^(attempt-1)`；最后加抖动 `uniform(0, cap*0.3)`（full jitter 精神，
避免多进程同时重试）。

`TelegramError.is_permanent` 为真的错误，`tools/tg_call.py` 会直接放弃，不重试。

---

## 8. 限流

官方限制：**同一会话每秒不超过 1 条**（短时突发允许，之后 429）；一个群每分钟不超过 20 条；
广播约每秒 30 条。

`tools/tg_call.py` 自己实现节流（`_Throttle` 类）：

- **按 chat_id 分开**：每个 chat 一把锁。同 chat 的发送排队，间隔 >= **1.1 秒**（留 0.1 秒余量）；
  不同 chat 互不阻塞，可以并行。
- 发送文件和发送文字**各占一个时隙**（两者都是一条消息）。
- 429 兜底：即使自己节流了，Telegram 仍可能返回 429，这时走上面的退避重试。

---

## 9. 发文件（file_id 缓存）

`tg_call(chat_id, file_path=..., caption=...)` 走 `sendDocument`：

- **首次发送**：手写 multipart/form-data 上传。文件内容**按块读**（`CHUNK_SIZE = 64 KB`），
  不整个读进内存；`Content-Length` 提前按文件大小算好，走普通 POST 而不是 chunked。
- **字段名用 `attach://` 引用**：普通字段 `document` 的值是 `attach://aisc_file_0`，
  文件部分的字段名是 `aisc_file_0`。
  兜底：如果 Telegram 返回 400，自动改用浏览器上传方式（文件部分字段名直接叫 `document`）重试一次。
- **caption**：作为附件说明，超过 1024 字符自动截断（官方 `sendDocument.caption` 上限 0-1024）。
- **file_id 缓存**：上传成功后把返回的 `document.file_id` 存进 `state/tg_fileids.json`，
  同一文件再发时直接传 file_id，**零字节上传**。
  - 缓存键 = **绝对路径 + size + mtime**。文件内容改了（size 变）或 mtime 变，缓存自动失效。
  - 缓存里额外记一个 **bot 指纹**（token 的 sha256 前 16 位）。**file_id 只对本 bot 有效**，
    换 bot / 换 token 就整份缓存作废，绝不跨 bot 复用。
- **两个都给**（`text` 和 `file_path`）：先发文件（带 caption），再发 text。
- **chat_id 缺省**：用 `TELEGRAM_DEFAULT_CHAT_ID`。

返回给模型的简短文字，例如：
- `"已发送文件：report.pdf（102400 字节，已缓存 file_id）"`
- `"已发送文件（file_id 命中，零字节上传）：report.pdf（102400 字节）"`
- `"已发送文字消息（chat_id=555111222 message_id=42）。"`

---

## 10. 自测怎么跑

```bash
cd ~/innovative/aisc
/usr/bin/python3 tg/selftest.py          # 32 项
/usr/bin/python3 tg/client.py --selftest # 同上，另一种入口
/usr/bin/python3 tg/gateway.py --selftest
```

全部 **mock**，不联网、不烧钱、不花钱：

- HTTP 层替换 `tg.client._do_request`（假响应序列、假 sleep、假随机数）
- 临时目录 + 临时 sqlite + 临时缓存文件，测完删

覆盖的项：

| 组 | 覆盖内容 |
|---|---|
| multipart | body 布局（boundary / 字段名 / 文件内容 / Content-Length 一致）、大文件分块流式读、`attach://` 引用 |
| file_id 缓存 | 命中、文件变了失效（size 变 / mtime 变）、换 bot 不复用 |
| 429 | 读 `retry_after` 退避重试、重试到上限抛错 |
| 错误分类 | 403 initiate / 403 blocked / 400 chat not found / 400 其它 / 401 / 5xx 重试 / 永久错误不重试 |
| token | 环境变量两个名字的优先级、异常和日志里不出现 token、`mask_token` 生效 |
| Update 解析 | 只有 message / 只有 callback_query / 空 update / caption 当文本 / 11 种非文本消息全忽略 / 其它 update 类型忽略 |
| 幂等 | 同一 `update_id` 只处理一次；重复投递不调 agent 不发消息；跨进程（重开 db）仍然记得 |
| callback_query | 确实调了 `answerCallbackQuery`，参数正确 |
| 节流 | 同 chat 间隔 >= 1.1 秒，不同 chat 不互相阻塞 |
| tg_call | 先发文件再发文字、multipart body 内容正确、第二次走 file_id 零字节、caption 截断 |
| forward 模式 | update 原样转发给 runtime 的 `/tg/webhook` |
| setup_webhook | secret_token 合法性校验、offset 持久化 |

另有一个 mock 全流程演示（真的起 HTTP 服务打自己，假 Telegram API）：

```bash
/usr/bin/python3 tg/mock_webhook_demo.py
```

演示脚本自己设 `AISC_TG_MODE=local`，跑一遍：文本消息 → 重复投递 → 带 caption 的图片 →
无 caption 的图片 → callback_query → `/wake`，最后打印所有对 Telegram 的 API 调用。

---

## 11. 已知限制

1. **只处理文本**。photo / video / audio / voice / document / sticker / animation / location /
   contact / poll / venue 一律忽略，不回复。这是需求明确要求的，不是 bug。
   要支持别的类型，得改 `tg/gateway.py` 的 `NON_TEXT_KEYS` 和 `parse_update()`。
2. **`sendMessage` 超过 4096 字符会被截断**，不自动分段。需要长文本得自己切分后分多条发。
3. **群消息受隐私模式限制**。开启隐私模式时 bot 只收到明确指向它的命令和回复。
   群里要用得让用户发 `/start@yourbot` 或用 BotFather `/setprivacy` 关掉。
4. **forward 模式依赖 runtime 真有 `/tg/webhook`**。契约里 runtime 的 `POST /tg/webhook`
   是 B 实现的那份；独立跑法只是把 Telegram 的请求转过去，不重复做解析。
5. **file_id 缓存是本机的**。换机器 / 删 `state/tg_fileids.json` 会退回重新上传（只是费点流量）。
6. **上传文件上限 50 MB**（官方 sendDocument 限制）。
7. **`/wake` 的 agent 调用**同样依赖 handler 注册或 `/agent` 端点存在，否则会返回失败说明。
8. **webhook 要求公网 HTTPS + 特定端口**，本地开发请用 poll 模式。

---

## 12. 踩过的坑

- **`urllib` 不会自动给流式 body 算 Content-Length**。`http.client` 遇到没有 `Content-Length` 头的
  文件状 body 会改用 chunked 编码，而 Telegram 不一定接受。所以 `tg/multipart.py` 里
  `MultipartBody` 实现了 `__len__`，并且手动设了 `Content-Length` 头。
- **multipart 的 part 顺序不能乱**。一开始把文件头和文件内容塞进同一个 segment，
  结果文件头被吞了。改成「头一个 segment、文件内容一个 segment（按块读）、`\r\n` 一个 segment」。
- **Python 3.9 的 `urllib.request.Request.data` setter 会清掉已有的 Content-length 头**（源码里
  `data` setter 发现值变了就 `remove_header("Content-length")`，因为长度可能是为旧值算的）。
  所以 `Content-Length` 必须跟着 `data` 一起在 `Request(...)` 的 `headers` 参数里传，
  不能先 `add_header` 再赋 `.data`。
- **Python 3.9 没有 `X | None` 注解**。全部用 `Optional[X]` / `List[X]` / `Dict[K, V]`。
- **token 变量名改过**：现在是 `AISC_TG_BOT_TOKEN` 优先，`TELEGRAM_BOT_TOKEN` 兜底，两个都认。
