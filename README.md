# after-sales-agent

`Python 3.11` · `FastAPI` · `Codex app-server` · `MySQL 8` · `Redis 7` · `Docker Compose`

**多租户电商售后 Agent 后端**：双路径分流——订单卡片直查不调用模型，复杂售后对话交给只读 Codex Agent 输出提案；最终状态由服务端确定性状态机校验并提交。模型提供方不写死，默认示例为 DeepSeek，可替换为任何兼容 Codex Responses API 的提供方。

<p align="center">
  <a href="docs/screenshots/phase4-demo.png"><img src="docs/screenshots/phase4-demo.png" alt="演示页：订单卡片、真实对话与客服审核队列" width="49%" /></a>
  <a href="docs/screenshots/phase4-demo-workflow.png"><img src="docs/screenshots/phase4-demo-workflow.png" alt="演示页：确认、审核建单与 SSE 对话" width="49%" /></a>
</p>

> 截图来自 Docker Compose 启动的 MySQL 8.0.46 + Redis 7.4.12 环境。

> **文档**：[业务逻辑与规则](docs/业务逻辑.md) · [技术实现方案与实现记录](docs/技术实现方案.md)

## 架构与状态机

```mermaid
flowchart LR
    DB[("MySQL 8<br/>申请 / 版本 / 工单 / 幂等 / 审计")]
    REDIS[("Redis 7<br/>申请锁 / 令牌桶")]

    subgraph PATH_A ["路径 A · 订单卡片直查"]
        direction LR
        CARD["订单卡片"] --> AUTH_A["鉴权 + 订单归属"] --> ORDERS["OrderReadService"] --> DB
    end

    subgraph PATH_B ["路径 B · 售后对话（校验提交后输出 SSE）"]
        direction LR
        PAGE["演示页 / API 调用方"] --> AUTH_B["鉴权 + 租户校验"] --> LIMIT["用户级令牌桶<br/>锁前限流"] --> LOCK["申请锁<br/>owner_token"] --> GATE["模型并发队列<br/>信号量 + 有界等待"] --> ORCH["AgentTurnOrchestrator"]
        ORCH -->|"prompt"| CODEX["Codex app-server"]
        CODEX -->|"AgentTurnProposal"| ORCH
        CODEX -->|"模型推理"| MODEL["模型提供方<br/>Codex custom provider（可配置）"]
        CODEX -->|"只读工具调用"| TOOLS["4 个只读工具"]
        TOOLS -->|"只读结果"| CODEX
        ORCH -->|"校验、CAS 提交"| STATE["服务端确定性状态机"]
        STATE --> DB
        ORCH -->|"提交后 SSE"| PAGE
    end

    LOCK -.-> REDIS
    LIMIT -.-> REDIS
```

### 状态机

```mermaid
stateDiagram-v2
    [*] --> collecting
    collecting --> awaiting_confirmation: 必填字段齐全，生成草稿
    awaiting_confirmation --> collecting: 清空字段或切换诉求后缺项
    awaiting_confirmation --> pending_review: 买家确认当前 revision
    pending_review --> awaiting_confirmation: 审核前修改后仍齐全，旧确认作废
    pending_review --> collecting: 审核前修改后缺必填
    pending_review --> approved: 客服批准并建单
    pending_review --> rejected: 客服驳回
    collecting --> escalated: 无适用条款 / 高风险
    awaiting_confirmation --> escalated: 无适用条款 / 高风险
    pending_review --> escalated: 无适用条款 / 高风险
    approved --> [*]
    rejected --> [*]
    escalated --> [*]
```

**不变量**：状态只由服务端确定性代码提交；`revision` 乐观锁阻止旧版本确认/审核，`tickets.application_id` 唯一阻止重复建单。

## 设计要点

| 关注点 / 痛点 | 机制 | 代码入口 |
| --- | --- | --- |
| **安全隔离**：模型越权、读取本地配置或越界写状态 | 服务端注入 `user_id` 与申请上下文；Codex 只暴露 4 个只读动态工具；关闭 Codex 内置 shell、联网搜索、浏览器/电脑操作、应用/插件、Code Mode 等能力；模型 API Key 只经子进程 env 传入 | [`app/auth.py`](app/auth.py)、[`app/agent/tools.py`](app/agent/tools.py)、[`app/agent/codex_runtime.py`](app/agent/codex_runtime.py) |
| **申请级并发**：同一申请被对话、确认、审核同时修改 | Redis 锁 `SET NX PX` + 随机 owner_token + TTL/3 续期 + Lua 比较释放；提交前检查锁归属；MySQL revision/status CAS 是最终正确性兜底 | [`app/application/turn_lock.py`](app/application/turn_lock.py)、[`app/application/orchestrator.py`](app/application/orchestrator.py) |
| **幂等与重复建单**：重试请求重复确认、重复审核或重复建单 | `Idempotency-Key` 持久化 processing claim 与首次响应；请求体 SHA-256 防止同键不同请求；条件 UPDATE + `tickets.application_id` 唯一 | [`app/application/idempotency.py`](app/application/idempotency.py)、[`app/application/applications.py`](app/application/applications.py)、[`app/application/reviews.py`](app/application/reviews.py)、[`app/domain/models.py`](app/domain/models.py) |
| **流式一致性**：回复已发出但状态没提交、或失败后留下半截回复 | 模型输出 `AgentTurnProposal` → 网关校验并 CAS 提交 → 成功后发 `application.updated` → `message.delta`；校验失败只有 `turn.error`，没有半截回复 | [`app/agent/schemas.py`](app/agent/schemas.py)、[`app/application/orchestrator.py`](app/application/orchestrator.py) |
| **过载保护**：单用户刷接口、模型调用打满资源 | 对话在申请锁前做 Redis Lua 令牌桶判定；突发直接放行，不足但等待 `≤ max_soft_wait_ms`（默认 3s）时预扣令牌并经 SSE 发 `rate_limit_waiting`，等待期间不占申请锁；超界返回 429 + `Retry-After`，创建申请始终快速失败，幂等重放不扣额度；每 worker 模型信号量 + 有界等待队列，订单查单不进入模型队列 | [`app/application/rate_limit.py`](app/application/rate_limit.py)、[`app/application/orchestrator.py`](app/application/orchestrator.py)、[`app/application/model_gate.py`](app/application/model_gate.py)、[`app/api/routes.py`](app/api/routes.py) |
| **长对话事实漂移**：线程或旧上下文携带过期字段 | 每轮调用前重读 MySQL 最新申请快照；Codex thread 仅提供对话连续性；`thread/resume` 失败自动新建线程并从业务状态重建 | [`app/application/conversations.py`](app/application/conversations.py)、[`app/agent/prompt.py`](app/agent/prompt.py)、[`app/application/orchestrator.py`](app/application/orchestrator.py) |

只读工具：`get_order_context`、`list_open_applications`、`load_skill`、`read_policy`。  
重试策略：限流错误最多 6 次指数退避，超时或结构错误最多快速重试 1 次。

## 测试与压测

| 验证项 | 结果（实测） | 复现入口 |
| --- | --- | --- |
| 自动化测试 | **66 passed**：59 项 SQLite + 真实 Redis 7；7 项真实 MySQL 8 集成测试 | 见下方命令 |
| Redis 令牌桶 / 柔性等待 | 突发容忍、令牌补充、预扣槽位与超界拒绝；等待期间不占申请锁，SSE 先发 `rate_limit_waiting`，断连立即取消 | [`tests/test_rate_limit.py`](tests/test_rate_limit.py) |
| 双 worker 并发/幂等 E2E | `tickets=1`，`confirm_audits=2`（两个申请各 1 条确认审计），`idempotency_records=3`；Redis 锁跨 worker 生效，并发确认/审核只产生一次业务写入 | [`scripts/e2e_phase3.py`](scripts/e2e_phase3.py) |
| 真实模型提供方 E2E（DeepSeek 示例） | `final_status=approved`、`messages=6`；首轮调用 `load_skill`、`read_policy`，跨轮恢复线程并切换诉求 | [`scripts/e2e_deepseek.py`](scripts/e2e_deepseek.py) |
| 订单直查压测 | 2000/2000 成功；**785.4 RPS**；p50 60.72 ms、p95 80.37 ms、p99 90.55 ms | [`scripts/load_test.py`](scripts/load_test.py) |
| 模型并发 / 超时重试 | 5 个并发回合：4 个 SSE 200 + 1 个 503 `model_queue_full`；2 个排队；4 个发生一次 `timeout` 快速重试并以 `model_timeout` 结束；结束后 `in_flight=0`、`queued=0` | 同上，`--mode all` |
| 演示页真实浏览器验证 | Chrome + CDP 完整走通“订单 → 对话 → 确认 → 审核建单”；无 JS 运行时错误；截图徽标显示 `mysql` | 见首屏截图 |

```bash
docker compose up -d
uv run pytest -q
AFTERSALES_TEST_MYSQL_URL='mysql+pymysql://after_sales:after_sales@127.0.0.1:3307/after_sales_test' uv run pytest -q
uv run python scripts/e2e_phase3.py && uv run python scripts/e2e_deepseek.py && uv run python scripts/load_test.py --mode all
```

## 快速开始

需要 Python 3.11–3.13、[uv](https://docs.astral.sh/uv/)、Docker、Codex CLI，以及一个 Responses 兼容模型提供方的 API Key。

```bash
docker compose up -d
cp .env.example .env   # 填模型 API Key（默认示例 DeepSeek；提供方与其余参数见 .env.example）
uv sync && uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- 演示页：<http://127.0.0.1:8000/demo/>
- API 文档：<http://127.0.0.1:8000/docs>
- 健康检查：<http://127.0.0.1:8000/api/v1/health>

演示 token：买家 `demo-buyer-token`，客服 `reviewer-token`。

## 项目结构

```text
.
├── app/
│   ├── agent/               # Codex app-server 接入、prompt、只读工具、proposal schema
│   ├── api/                 # REST、SSE、健康检查
│   ├── application/         # 状态机、编排、申请锁、幂等、限流、模型队列
│   ├── domain/              # 领域模型、状态、Skill、条款、风险
│   ├── infra/               # 凭证存储、种子数据
│   ├── web/                 # 零构建演示页（HTML/CSS/JS）
│   ├── auth.py              # Token → Principal，角色与租户校验
│   ├── config.py            # pydantic-settings 配置与模型提供方解析
│   ├── db.py                # MySQL/SQLite 引擎与建表锁
│   ├── factory.py           # 应用装配、静态资源与生命周期
│   └── main.py              # FastAPI 入口
├── docs/                    # 业务逻辑、技术方案、演示截图
├── docker/                  # MySQL 初始化脚本
├── knowledge/               # policies.json、seed.json
├── scripts/                 # 并发/模型 E2E、压测
├── skills/                  # main / return / exchange SKILL.md
├── tests/                   # pytest 回归与 MySQL 集成测试
├── docker-compose.yml       # MySQL 8 + Redis 7
├── pyproject.toml
└── .env.example
```

## 已知限制与路线图

### 工程权衡

- **模型并发队列按 worker 隔离**：信号量与等待队列是每 worker 进程内全局，多 worker 不合并；申请锁和用户限流通过 Redis 跨 worker 生效，模型队列后续可演进为跨 worker 的 Redis 分布式信号量。
- **先提交再流式输出**：`message.delta` 是校验并 CAS 提交后的已校验文本，不是模型 token 的实时透传；用首字延迟换状态一致性，避免“回复说办好了但状态没变”或半截失败回复。
- **生产级隔离尚未完成**：Codex 当前与网关运行在同一操作系统用户下；生产部署仍需独立进程用户/容器、出站网络白名单、密钥托管和集中审计。

### 路线图

- Redis 分布式模型信号量或集中式模型调度，实现跨 worker 的全局并发上限。
- 为令牌桶补充自适应速率与限流观测指标，并补充跨 worker 的模型队列指标。
- 生产部署加固：独立进程用户/容器、出站网络白名单与密钥托管。
