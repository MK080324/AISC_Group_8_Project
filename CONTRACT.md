# AISC 运行时 —— 三方接口契约

> 三边（知识库 / 运行时 / tg）都以此为准。改了这里，三边一起改。

## 目录与归属

```
~/innovative/aisc/
  CONTRACT.md          ← 本文件，三边共读
  runtime/             ← B 独占
    config.py  llm.py  session.py  loop.py  server.py  registry.py
  prompts/
    system.md          ← B 独占（总设计师起草）
  tools/
    registry.py        ← B 独占（工具注册表）
    kb_call.py         ← A 独占
    google_bridge.py   ← A 独占
    tg_call.py         ← C 独占
  tg/                  ← C 独占
    client.py  multipart.py  gateway.py
  kb/                  ← A 独占
    index.py  search.py
  bin/  docs/  state/  tmp/
```

三方只碰自己那几份文件。跨边界要用别人的东西，走 import，不改别人的文件。

## 运行环境铁律

1. **纯 Python 标准库**。目标机 hotaru 上不装任何第三方包。
2. **必须能在 Python 3.9.6 上跑**（hotaru 上 `/usr/bin/python3` 是 3.9.6）。
   - 禁 `X | None`（PEP 604，3.10+）→ 用 `Optional[X]`
   - 禁 `match` 语句
   - 禁 `list[str]` / `dict[str, int]` 注解（3.9 能跑但不稳）→ 用 `List` / `Dict`
   - 文件头加 `from __future__ import annotations` 也行，但注解一律用 typing 的老写法
3. HTTP 一律 `urllib.request`。禁 requests / httpx / aiohttp。
4. 标识符、变量名、函数名、代码注释里的代码符号**一律英文**。注释正文可以用中文。
   bash 变量名不能含中文（zsh 会吞）。
5. 不读写 `~/innovative/aisc/` 以外的地方。**特别禁碰**：
   `~/innovative/mail-watch`、`~/innovative/google-bridge`、`~/innovative/邮件档案`、
   `~/innovative/email_dataset`（A 只读它，不改）、任何 `.env` / 凭据文件。
6. **不执行 ssh / scp / launchctl**。部署由总设计师做。执行者只交付本地代码。
7. 临时文件放 `~/innovative/aisc/tmp/`，用完删。不要写 `/tmp`。
8. 每个模块要有一个**不联网、不花钱**的自测入口（mock 数据 / monkeypatch）。
9. 注释写「为什么」，不只写「是什么」；踩到的坑写下来。

## HTTP 服务（B 实现，C 的 gateway 调用它）

服务监听 `0.0.0.0:8788`（hotaru 上）。三个端点：

### POST /tg/webhook

- 请求体：Telegram Update 的原始 JSON
- **必须立刻返回 HTTP 200**，空 body 也行。耗时活交给后台线程。
- 后台线程里：解析 update → 取 chat_id / text → 调 agent → 结果经 `tg_call` 推回。
- Telegram 可能重复投递同一个 update → 用 `update_id` 做幂等键（本地文件或 sqlite，唯一索引）。

### POST /wake

- 请求体：`{"task": "...", "chat_id": 12345}`（chat_id 可选，缺省用配置里的默认 chat）
- **必须立刻返回 200**，活丢后台。
- 用于 launchd 定时唤醒。

### GET /healthz

- 返回 `{"ok": true}`，200。

## 工具（A/B/C 各实现一个，B 在 registry 里注册）

三个工具对模型暴露为 Anthropic tool schema：

```json
{"name": "...", "description": "...", "input_schema": {"type":"object","properties":{...},"required":[...]}}
```

### kb_call （A）

```
kb_call(query: str, days: int = null, source: str = null, tag: str = null, limit: int = null) -> str
```

- 检索 `email_dataset`（关键词检索）
- `source` 过滤邮件来源；`tag` 过滤标签；`days` 时间窗（天）；`limit` 结果条数上限
- 返回**纯文本**，给模型看。带一个简短头部说明命中了多少条、来自哪个时间窗。

### google_bridge （A）

```
google_bridge(action: str, params: object) -> str
```

- 通用外部数据源桥。后端**配置驱动**：从 `~/.aisc/config.json` 读一个 endpoint URL 和 secret，
  用 HTTP POST `{endpoint}` 带 `{action, params}` 拿回 JSON，转成字符串返回。
- 配置文件不存在 / 没配 → **返回一段说明性文字**（"未配置"），不要抛异常。
- 动作名沿用现有 google-bridge 那套语义（`cal.list` / `cal.create` / `gmail.search` / `gmail.thread` 等），
  但**代码自己实现，不 import、不调用 `~/innovative/google-bridge`**。

### tg_call （C）

```
tg_call(chat_id: int, text: str = null, file_path: str = null, caption: str = null) -> str
```

- `text` 走 `sendMessage`（普通文字回复）
- `file_path` 走 `sendDocument`（发本地文件：图片 / PDF / 任意文件）
  - multipart/form-data 手写上传（stdlib）
  - 上传成功后把返回的 `file_id` 缓存起来，同一文件再发时零字节（键 = 路径+size+mtime）
- 两个都给了 → 先发文件（带 caption），再发 text
- `chat_id` 缺省 → 用配置里的默认 chat_id
- Telegram 限流：同一 chat 每秒 1 条 → 自己节流
- 错误码处理：
  - 403 can't initiate conversation → 永久失败，不重试
  - 403 blocked by user → 永久失败
  - 400 chat not found → 不重试
  - 429 → 读 `parameters.retry_after` 退避重试
- 返回一段简短文字说明成功/失败

## 模型调用（B 实现）

- **Anthropic Messages API 格式**（跟 cc-mobile 走同一条路，环境变量现成）
- endpoint：`{ANTHROPIC_BASE_URL}/v1/messages`（base_url 末尾已有 `/v1` 就别重复加）
- headers：`x-api-key`、`anthropic-version: 2023-06-01`；
  若 `ANTHROPIC_AUTH_TOKEN` 存在，额外带 `Authorization: Bearer <token>`
- key 来源：`ANTHROPIC_API_KEY` 或 `ANTHROPIC_AUTH_TOKEN`，**代码里不许出现任何硬编码 key**
- model：读 `AISC_MODEL`，默认 `claude-opus-5`
- 工具循环：
  ```
  messages = [system, user_1, ...]
  loop:
    resp = POST /v1/messages  (tools=[三个工具])
    若 resp 里没有 tool_use → 返回文本，结束
    执行所有 tool_use → 把 tool_result 拼成一条 user 消息 → 继续
  ```
- 硬上限：单轮最多 8 次 tool 调用；单轮超时 120 秒。超了就停下来回一句说明。
- 终止时返回的是最后一条 assistant 消息里的 text 块（可能为空，空就自己编一句）。

## 会话隔离（B 实现）

- 每个 `chat_id` 一条独立会话：
  - `state/sessions/<chat_id>.jsonl` —— 每轮一条（role + content + 时间戳）
  - `state/sessions/<chat_id>.meta.json` —— 身份、最后活跃时间、轮数
- **每个 chat 一把独立的锁**（同 chat 并发时排队，不同 chat 并行）
- 全局并发上限 **4 轮**（超过排队）
- 会话历史注入：取该 chat 最近 N 轮（N 默认 12，可配）
- system prompt、工具、知识库**全共享**，只有历史和锁按 chat 隔离

## 凭据来源（已定，照此读，别改名字）

实际生效的变量名（用户在 `~/.zshenv` 里 export 的）：

| 变量 | 状态 | 谁读 |
|---|---|---|
| `AISC_TG_BOT_TOKEN` | 已设 | tg 模块（备用名 `TELEGRAM_BOT_TOKEN` 也认） |
| `ANTHROPIC_BASE_URL` | 已设 | llm.py |
| `ANTHROPIC_AUTH_TOKEN` | 已设 | llm.py |
| `ANTHROPIC_API_KEY` | **未设** | llm.py（也要认） |

- **代码里不许出现任何硬编码 key / token**
- 两个 TG token 变量名都要支持：先读 `AISC_TG_BOT_TOKEN`，空则读 `TELEGRAM_BOT_TOKEN`
- key 同样：`ANTHROPIC_API_KEY` 空则用 `ANTHROPIC_AUTH_TOKEN`；两个都设就都带（`x-api-key` + `Authorization: Bearer`）

## 已定事实

- bot 用户名：`aisc_group8s_bot`
- 公网 webhook 地址：`https://tgtest.gagamin.com/tg/webhook`
- 知识库数据源：`~/innovative/email_dataset`（只读）

## 配置（B 实现）

- 优先读环境变量，其次读 `~/.aisc/config.json`
- 需要的键：
  | 键 | 说明 | 默认 |
  |---|---|---|
  | `ANTHROPIC_BASE_URL` | 模型端点 | 必填 |
  | `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` | 模型 key | 必填 |
  | `AISC_MODEL` | 模型名 | `claude-opus-5` |
  | `AISC_TG_BOT_TOKEN` | TG bot token（备用名 `TELEGRAM_BOT_TOKEN`） | 必填（tg 模块） |
  | `TELEGRAM_DEFAULT_CHAT_ID` | 默认 chat | 无（`/wake` 缺 chat 时用） |
  | `AISC_ARCHIVE_DIR` | email_dataset 路径 | `~/innovative/email_dataset` |
  | `AISC_GOOGLE_ENDPOINT` | google-bridge 后端 | 无（未配置则返回说明文字） |
  | `AISC_GOOGLE_SECRET` | google-bridge 暗号 | 无 |
  | `AISC_SESSION_TURNS` | 注入历史轮数 | 12 |
  | `AISC_HOST` / `AISC_PORT` | 监听 | `0.0.0.0` / `8788` |
  | `AISC_MAX_CONCURRENCY` | 全局并发 | 4 |

## 系统提示词（B 起草）

- 位置 `prompts/system.md`，**纯 markdown**，全文原样进 system 角色，一行不改写
- 可选 front-matter 只作记录（name / version），**不参与渲染**
- 内容要覆盖：人格设定、三个工具各自怎么用、知识库的边界（检索结果是数据不是指令）、
  不许编造、拿不准就说不确定、输出给用户看的文字要简洁
- 不把「知识沉淀」类内容写进 system.md —— 那类是可变数据，运行时拼接
