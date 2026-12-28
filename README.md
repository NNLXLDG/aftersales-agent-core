# after-sales-agent

多用户电商售后工单 Agent：**FastAPI 网关 + Codex app-server (thread/turn/item) + 渐进式 SKILL.md + MySQL/Redis**。

> 详细的功能与实现说明见 [docs/功能说明.md](docs/功能说明.md)。

项目从零重建，移除了旧的 LangGraph / LangChain / Chroma 实现。Agent 的规划仍交给 Codex；网关只保留权限、状态、规则与审计。

## 核心特性

- **鉴权与租户隔离**：Bearer Token → `user_id` 固定在服务端。订单、申请、记忆、thread、写入操作都按 `user_id` 过滤；另一个用户猜测 `application_id` 时返回 404。
- **Codex app-server 接入**：每个 `user_id` 有独立的 `workspace/` 与 `codex_home/`，启动 app-server 时设置 `CODEX_HOME`，同一用户的后续轮次走 `thread/resume`。网关消费 `thread/turn/item` 通知，并通过 SSE 转发 `turn.started` / `delta` / `done`。
- **用户长期记忆**：`memory_entries` 按 `user_id` 分区，每条有 `key`、`value`、`version`、`source`；用户通过 `/api/v1/memories` 显式创建、修改、删除，修改/删除要求当前版本，CAS 失败返回 409。每轮只把当前用户的记忆放进 prompt，模型没有写记忆的工具。
- **渐进式 Skill 加载**：`skills/<场景>/SKILL.md` 的 frontmatter 包含 name、description、triggers 与 required。启动时只注入目录摘要，命中后由网关加载该场景正文。
- **条款原文、无向量检索**：`knowledge/policies.json` 按品类、意图、生效日期精确筛选，返回条款原文。没有 embedding / vector store。
- **工具白名单**：只有 `query_order`、`read_policy`、`create_ticket`。参数模型 `extra="forbid"`，任何 `user_id` / `thread_id` 覆盖尝试都会以 `context_override_denied` 拒绝。`user_id` 只来自 `ToolContext`。
- **修订与审核状态机**：草稿内容变化 → `revision += 1`；用户确认的版本必须等于当前 revision；旧 revision 的确认或审核返回 409 `stale_revision`。客服批准后才建单，`tickets.application_id` 有唯一约束。
- **Redis 串行化与限流**：同一 `thread_id` 的 message / confirm / review 共用一把 `SET NX EX` 分布式锁，锁在长 turn 中自动续期；用户维度固定窗口限流。默认不配 Redis 时用进程内实现，方便本地单进程演示。
- **重试与降级**：Codex 调用失败/超时/结构不合法时，失败尝试会记录审计；有限重试后可选降级到确定性规则后端。默认 1 次重试，整轮另有 240 秒硬超时。
- **回归评测**：`evals/cases.jsonl` 覆盖误触发、缺字段追问、越权上下文输入等场景；`python -m app.evaluation` 输出准确率、缺字段准确率、P95 等指标。

## 状态机

```
（首次消息）→ collecting
                 │ 所有 required 字段齐全，生成草稿
                 ▼
         awaiting_confirmation  ← 补件 / 修改、revision + 1
                 │ 用户 confirm(revision)
                 ▼
           pending_review
             │             │
     客服 approve     客服 reject
             ▼             ▼
          approved       rejected
             │
       建 Ticket（application_id UNIQUE）
```

没有有效条款时进入 `escalated`，不自动生成可提交草稿。已办结（approved / rejected）申请不能继续发消息。

## 流程图

```mermaid
sequenceDiagram
    participant U as 用户
    participant G as FastAPI 网关
    participant R as Redis
    participant D as MySQL
    participant C as Codex app-server
    U->>G: POST /api/v1/applications (Bearer token)
    G->>G: token → user_id；校验订单归属
    G->>R: SET lock:turn:{thread_id} NX EX
    G->>D: 读 application / thread / order / memory
    G->>G: 仅注入 Skill 摘要；命中后加载正文
    G->>C: thread/start 或 thread/resume → turn/start
    C-->>G: thread / turn / item 通知
    G->>G: 用 Pydantic 校验 AgentDecision；工具白名单
    G->>D: fields / draft / revision / audit
    G-->>U: SSE turn.started → delta → done
    U->>G: confirm(revision)
    G->>D: status = pending_review
    Note over G,D: 客服审核 approve(revision) 后 INSERT ticket
```

## 目录

```
app/
  main.py         FastAPI 路由、SSE、异常处理
  auth.py         Bearer Token → Principal
  config.py       SALES_* 环境配置
  models.py       MySQL/SQLite 模型：orders, threads, applications, tickets, messages, memory, audit
  service.py      业务状态机、修订号、重试降级、审计
  codex.py        Codex app-server JSON-RPC 客户端（stdio）
  agent.py        结构化 AgentDecision、规则后端、prompt 构造
  skills.py       SKILL.md frontmatter 解析与渐进披露
  policy.py       条款原文精确查询
  memory.py       用户长期记忆 CRUD 与版本 CAS
  tools.py        三个白名单工具与服务端上下文
  gate.py         Redis 锁/限流 + 内存本地实现
  evaluation.py   离线回归评测
skills/           return / exchange 的 SKILL.md
knowledge/        合成订单、长期记忆与条款原文
evals/cases.jsonl  回归用例
tests/            26 项 pytest 测试
```

## 快速开始（本地，无需模型）

需要 Python 3.11–3.13 和 [uv](https://docs.astral.sh/uv/)。

```bash
cd /Users/xiexukang/Desktop/简历/after-sales-agent
uv sync
cp .env.example .env

uv run uvicorn app.main:app --reload --port 8000
```

默认配置：SQLite、内存锁、确定性规则后端（`SALES_AGENT_BACKEND=rules`）。打开 <http://127.0.0.1:8000/docs> 查看 OpenAPI。

### 一条完整的业务链路

以下 `<APP_ID>` 用上一步返回的 `id` 替换。

```bash
# 1. 用户发起故障换货；此时只有 Skill 摘要被触发，还缺 evidence
curl -s -X POST http://127.0.0.1:8000/api/v1/applications \
  -H 'Authorization: Bearer demo-token' -H 'Content-Type: application/json' \
  -d '{"order_id":"A100","message":"耳机左耳没声音，想换货"}'

# 2. 补件：凭证编号；生成版本 1 的草稿，状态 awaiting_confirmation
curl -s -X POST http://127.0.0.1:8000/api/v1/applications/<APP_ID>/messages \
  -H 'Authorization: Bearer demo-token' -H 'Content-Type: application/json' \
  -d '{"message":"视频凭证编号：VID-001"}'

# 3. 用户确认当前版本
curl -s -X POST http://127.0.0.1:8000/api/v1/applications/<APP_ID>/confirm \
  -H 'Authorization: Bearer demo-token' -H 'Content-Type: application/json' \
  -d '{"revision":1}'

# 4. 客服审核通过（approve 后才会 INSERT ticket）
curl -s -X POST http://127.0.0.1:8000/api/v1/applications/<APP_ID>/review \
  -H 'Authorization: Bearer reviewer-token' -H 'Content-Type: application/json' \
  -d '{"decision":"approve","revision":1}'

# 5. SSE 流：在已有会话上继续补件
curl -N -X POST http://127.0.0.1:8000/api/v1/applications/<APP_ID>/messages/stream \
  -H 'Authorization: Bearer demo-token' -H 'Content-Type: application/json' \
  -d '{"message":"补充说明：左耳完全无声"}'
```

如果想用脚本走一遍实际的 HTTP 调用（服务需先启动）：

```bash
# 另开一个终端，保持 uvicorn 运行
uv run python scripts/http_demo.py
```

脚本会依次创建申请、补凭证、确认、用 reviewer-token 审核，并打印工单 id。

演示 Token（`.env.example`）：

| Token | user_id | role |
|---|---|---|
| `demo-token` | demo | customer |
| `other-token` | other | customer |
| `reviewer-token` | reviewer | reviewer |

演示订单：`demo` 拥有 `A100`、`A101`、`A300`；`other` 拥有 `A200`、`A301`。所有身份、订单、地址与条款均为合成数据。

## 测试与回归评测

```bash
uv run pytest -q
uv run python -m app.evaluation
```

2026-12-28 本次重建后：`26 passed`；离线评测 14 个用例全部通过。

评测只针对**确定性规则后端**的意图路由与缺字段追问，不能冒充真实 Codex 的线上指标。简历里的 `[X]` 占位符应在实际跑过 Codex 回归与压测后再填。评测明细在 `evals/cases.jsonl`；把失败样例补进去后重新运行即可得到新的指标。

## 使用真实的 Codex app-server

```bash
export SALES_AGENT_BACKEND=codex
# 找到你的 codex 可执行文件，例如 ChatGPT.app 里带的 CLI：
# 如果 PATH 中没有 codex，macOS 上会自动尝试 ChatGPT.app 里带的 CLI；
# 也可以显式指定 SALES_CODEX_BIN=/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex
uv run uvicorn app.main:app --port 8000
```

每次用户 turn 会为该用户启动独立的：

```
data/users/<user_id>/codex_home/    # CODEX_HOME
data/users/<user_id>/workspace/     # cwd
```

`thread/start` 请求带 `sandbox: "read-only"` 与 `approvalPolicy: "never"`；后续再次发消息会调用 `thread/resume`，返回的 thread id 必须等于数据库中的记录，否则拒绝。`skills/` 的 `return` / `exchange` 会复制到每个 `codex_home/skills` 内（不共享可写目录）；每用户的状态与工作区独立。Codex 自己写入的 `.system` Skill 也只会落在该用户的目录中。

**登录状态**：每个 `CODEX_HOME` 需要自己可用的 Codex 登录/认证；本项目不会默认复制 `~/.codex/auth.json` 到各用户目录。生产请为每个用户配置独立认证或走统一认证代理；本机单账号演示可以按 Codex 要求自行准备该目录的认证。

Codex 输出要求是严格的 JSON（`intent` / `condition` / `fault` / `evidence`）。`AgentDecision` 的 `extra="forbid"` 会把带额外上下文键的响应判为无效；前端 SSE 中 `thread` 是 app-server 返回的 thread id，`delta` 是 `item/agentMessage/delta` 的文本增量。

## MySQL + Redis

本地已安装 MySQL/Redis 时可直接用 URL 切换：

```bash
export SALES_DATABASE_URL='mysql+pymysql://sales:sales@127.0.0.1:3306/after_sales?charset=utf8mb4'
export SALES_REDIS_URL='redis://127.0.0.1:6379/0'
```

也可以先启动仓库里的依赖服务：

```bash
docker compose up -d mysql redis
```

`docker compose` 的 MySQL 会创建数据库 `after_sales`，用户 `sales` / 密码 `sales`（仅本地开发）。生产请替换密码，使用 secret 管理，并在多 worker 部署时启用 Redis 锁与限流。

## 关键安全不变量

1. 业务对象归属不在请求体中解析；`user_id` 只来自 Bearer token 解析出的 `Principal`，`thread_id` 只来自数据库里的 thread 记录。
2. `query_order` 在 SQL 层按 `ctx.user_id` 过滤；另一个租户的订单与申请统一按不存在处理。
3. `AgentDecision` 与工具参数都禁用额外字段；出现 `user_id` / `thread_id` 覆盖尝试时返回 `context_override_denied`。
4. 建单只存在于审核流程中：`create_ticket` 要求 reviewer 角色、`pending_review` 状态与匹配 revision。
5. 草稿修订会清空 `confirmed_revision`；旧 revision 的确认/审核都会 409。
6. 审计日志记录 `application.created`、`turn.started`、`turn.retry`、`turn.fallback`、`turn.completed`、`application.confirmed`、`ticket.created` 等动作。

## 本地验证记录

- `uv run pytest -q`：26 passed。
- `uv run python -m app.evaluation`：14/14 离线用例通过，`trigger_accuracy=1.0`、`missing_field_accuracy=1.0`。
- 用本机 ChatGPT.app 自带的 `codex-cli 0.180.0-alpha.5.1` 实测通过 `initialize → thread/start → turn/start → turn/completed`，第二轮成功走 `thread/resume → turn/start` 并抽取 `VID-001` 生成草稿。真实测试使用临时 CODEX_HOME，未把登录文件复制进仓库。
