# 2026.12.26 深度剖析 T3 Code 源码与 MemoBridge V2 架构对照

> **研究对象**：`pingdotgg/t3code`  
> **源码版本**：`00111cc2a661984ecb40415e9d34ce1544d4443d`，2026-12-25，`main` 分支  
> **研究目的**：为忆桥 MemoBridge V2 跨平台自主多智能体协作提供架构选型依据  
> **研究方式**：本地源码静态审阅，沿真实调用链、数据结构、SQL、适配器和测试用例交叉核对。未运行服务、安装依赖或修改文件，调研前后 Git 工作区均干净。  
> **对照边界**：忆桥 V1.3.2 以本次提供的技术底座为准。当前 T3 仓库未绑定忆桥项目作用域，未对忆桥自身源码做第二次审计。Windows 风险依据实现分析，未进行真实 CLI 兼容性实测。

---

# 一、执行摘要

## 1.1 最终决策

**推荐以路线②作为 MemoBridge V2 的核心架构，同时保留路线③作为可选集成能力。放弃路线①作为产品底座。**

具体而言：

- MemoBridge 保留 Python、SQLite、MCP 和现有轻量桌面壳。
- 自研一个轻量、持久化、可恢复的协作调度内核。
- 借鉴 T3 Code 的事件提交、命令回执、Provider Adapter、动态准入、上下文交接和工作树管理。
- 将 T3 Code 视为可选的多线程编码执行环境，通过 MCP 接入。
- 任何获授权的平台都能发起协作、成为当前任务的临时主控。
- MemoBridge 始终掌握任务归属、权限、写租约、路由决策、成果验收与长期记忆。

T3 Code 值得深入借鉴，但直接嵌入会让忆桥承担一套远超当前产品需求的运行时和维护成本。

## 1.2 七项关键发现

| 关键问题 | 源码核实结论 | 对 MemoBridge V2 的意义 |
|---|---|---|
| T3 是否只是多 CLI 聊天界面？ | 已具备完整的服务端编排、持久化任务和 Agent 委派能力 | 可以直接参考实际调度机制 |
| 是否支持 Agent 主动委派其他 Agent？ | 支持 `delegate_task`，包括跨 Provider、跨机器、等待、异步唤醒和取消 | 与 V2 目标高度重合 |
| 是否具备动态额度路由？ | 已有额度感知、默认模型回退、账号级动态限流、自动恢复以及机器负载均衡 | 应优先借鉴，避免从零设计 |
| 是否已经解决串行写入？ | 有线程锁、工作区锁、启动租约和条件更新，但没有覆盖整个 Agent 执行期的通用独占写租约 | V2 必须自行补齐 |
| 是否具备完整事件溯源？ | 事件驱动、事务投影、有限事件重放，已应用的持久化投影承担权威状态 | SQLite 足以实现类似模式 |
| 是否具备跨平台上下文接力？ | 支持 Provider 切换、线程 Fork、上下文回传、历史预算、跨机器迁移 | 可大幅减少接力机制探索成本 |
| 是否具备忆桥式长期记忆治理？ | 有历史检索和部分 Provider 原生记忆处理，未发现统一的跨项目记忆治理闭环 | MemoBridge 仍有清晰的独立价值 |

## 1.3 最值得带走的六个源码模块

| 优先级 | T3 Code 模块 | 借鉴价值 |
|---|---|---|
| P0 | `EventSink.ts` | 状态、事件、回执和待执行动作原子提交 |
| P0 | `ProviderAdapter.ts` | 将不同 CLI、SDK、ACP 的差异封装在适配器边界 |
| P0 | `DelegateLaunches.ts` | 账号级额度控制、动态降速、公平调度和恢复放量 |
| P0 | `OrchestratorMcpService.ts` | Agent 主动委派、跨平台子任务、结果回传 |
| P0 | `workspaceLease.ts` | 工作区身份归一化、多资源锁顺序、恢复操作互斥 |
| P1 | `ContextHandoffDelivery.ts` | 接力内容注入、投递确认、异常重复投递防护 |

---

# 二、仓库拓扑、核心技术栈与 Windows 兼容性

## 2.1 仓库拓扑

当前检出版本已经是一个规模较大的多端工程。

```text
t3code/
├── apps/
│   ├── server/                 Node 服务端、编排、Provider、Git、MCP
│   ├── web/                    React Web 客户端
│   ├── desktop/                Electron 桌面壳和后端管理
│   ├── mobile/                 React Native 移动客户端
│   ├── mobile-nitro/           新一代移动客户端
│   ├── docs/                   文档应用
│   └── marketing/              官网
│
├── packages/
│   ├── contracts/              数据模型、协议、Schema
│   ├── shared/                 通用运行时工具
│   ├── client-runtime/         多端共享连接与状态逻辑
│   ├── provider-core/          Provider 抽象
│   ├── provider-acp/           ACP 通用适配器
│   ├── provider-acp-registry/  ACP 注册表和本地 Agent
│   ├── effect-acp/             ACP 协议实现
│   ├── effect-codex-app-server/
│   ├── provider-cursor/
│   ├── provider-opencode/
│   ├── provider-copilot/
│   ├── provider-kiro/
│   ├── provider-fx/
│   ├── provider-pi/
│   ├── provider-muse/
│   ├── source-control-*/       多代码托管平台
│   ├── secret-provider-*/      密钥提供方
│   ├── ssh/
│   ├── tailscale/
│   └── terminal-ghostty/
│
├── native/
│   ├── apple-speech/
│   ├── browser-secret/
│   ├── libghostty-vt/
│   ├── resource-monitor/
│   ├── hyprland-snap-shot/
│   └── kde-snap-shot/
│
├── docs/
│   ├── internals/              架构决策与实现约束
│   ├── operations/             开发、部署、维护
│   └── user/                   用户文档
│
├── evals/                      模型行为评测
├── scripts/                    构建、开发、测试
└── .repos/                     上游参考源码
```

**真正需要研究的主体集中在 `apps/server/src/` 和 `packages/provider-*/src/`，桌面端只是其中一个入口。**

后文为减少重复，使用以下源码路径缩写，均相对于仓库根目录。

| 缩写 | 完整路径 |
|---|---|
| `S/` | `apps/server/src/` |
| `O/` | `apps/server/src/orchestration-v2/` |
| `P/` | `packages/` |
| `C/` | `packages/contracts/src/` |

所有行号对应本文固定的 Git 提交。

## 2.2 核心依赖

| 技术 | 当前源码版本或实现 | 源码依据 |
|---|---|---|
| Node.js | 仓库指定 `26.15.1` | `package.json:77` |
| Server Node 兼容范围 | `^22.16 \|\| ^23.11 \|\| >=24.10` | `apps/server/package.json:119` |
| pnpm | `12.26.0` | `package.json:79` |
| Effect | `4.2.2` | `pnpm-workspace.yaml:85` |
| TypeScript 工具链 | Effect tsgo `0.76.2` | `package.json:32,70` |
| React | `19.3.0` | `pnpm-workspace.yaml:96` |
| Electron | `44.13.3` | `apps/desktop/package.json:25` |
| React Native | `0.88.1` | `apps/mobile/package.json:128` |
| Vite Plus | `1.9.0` | `pnpm-workspace.yaml:102` |
| 终端 | `node-pty 1.2.0-beta.15` | `apps/server/package.json:78`、`pnpm-workspace.yaml:152` |
| SQLite | Node 内置 `node:sqlite` | `P/shared/src/nodeSqliteClient.ts:3,215-225` |
| Claude SDK | `@anthropic-ai/claude-agent-sdk 0.3.326` | `apps/server/package.json:37` |

### Effect 在这里承担什么职责

T3 Code 广泛使用：

- `Context.Service` 定义服务接口。
- `Layer` 构建服务依赖图。
- `Effect.gen` 编排异步业务。
- `Scope` 管理进程、连接和资源生命周期。
- `Stream` 处理 Provider 事件与实时订阅。
- `Schema` 进行消息校验、持久化编码及错误建模。
- `Semaphore`、`Ref`、`Deferred`、`Queue` 处理并发。

实际装配入口：

```text
S/server.ts:711-737,892
O/runtimeLayer.ts:79-121,350-429
```

核心符号：

```typescript
layerOrchestrationV2Runtime
layerOrchestrationApplication
layerEventInfrastructure
layerEventSink
layerCore
layerProduction
```

这意味着直接复制一个核心模块，往往会连带引入 Effect 服务体系、Schema、Provider Registry、共享运行时以及数据库实现。

**MemoBridge V2 应借鉴职责边界，继续使用 Python 原生的数据类、异步任务、上下文管理和 SQLite 事务。**

## 2.3 客户端与服务端分离

```mermaid
flowchart TB
    Web[Web 客户端]
    Desktop[Electron 桌面端]
    Mobile[移动端]
    External[外部 MCP 客户端]

    Web --> WS
    Desktop --> WS
    Mobile --> WS

    WS[WebSocket RPC] --> Server[Node Server]
    External --> MCP[MCP HTTP]
    MCP --> Server

    Server --> Orchestrator[Orchestration V2]
    Orchestrator --> SQLite[(SQLite)]
    Orchestrator --> Workers[Effect Workers]
    Workers --> Adapters[Provider Adapters]
    Adapters --> Agents[CLI / SDK / ACP]
```

实际实现证据：

- `apps/desktop/src/backend/DesktopBackendConfiguration.ts:588` 使用 `ELECTRON_RUN_AS_NODE`。
- `apps/desktop/src/backend/DesktopBackendManager.ts:580` 通过 spawner 启动后端。
- `S/server.ts:455` 配置 WebSocket。
- `S/ws.ts:1550,1813` 分别实现线程和 Shell 订阅。
- `P/client-runtime/src/state/environmentThreads.ts:1787,1895` 实现线程订阅与断线续接。
- `P/client-runtime/src/state/environmentShells.ts:1029` 实现环境概览订阅。

### 对忆桥的启示

现有 WinForms/WebView2 壳可以继续保留。

未来桌宠、管理面板、MCP、CLI、网页入口都应连接同一个协作内核。桌面壳关闭不应直接导致正在执行的协作任务丢失。

---

## 2.4 SQLite 的真实使用方式

数据库路径：

```text
S/config.ts:162
statev2.sqlite
```

关键配置见 `S/persistence/Sqlite.ts:82,105-117`。

```sql
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 5000;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;
```

服务端运行模式还会关闭 SQLite 自动 WAL checkpoint，由服务器自行管理。

`P/shared/src/nodeSqliteClient.ts` 进一步实现：

| 行号 | 机制 |
|---|---|
| 215–269 | Worker 持有 SQLite 连接，执行写入事务 |
| 269 | `BEGIN IMMEDIATE` |
| 374 | Worker 管理事务起止与提交批次 |
| 755–756 | 只读快照采用延迟事务 |
| 1207–1238 | 信号量与读写 Worker 管理 |

### 对忆桥的判断

忆桥现有 SQLite WAL 完全可以继续承担 V2 第一阶段的协作状态。

建议维持以下约束：

1. 一个权威写入服务。
2. 短事务。
3. 外部 CLI、网络请求、Git 操作全部在数据库事务外执行。
4. SQLite 保存任务意图、状态、租约和回执。
5. 跨机器通过服务 API 操作状态。

不建议为了多智能体调度立即引入 PostgreSQL、Redis、Kafka 或独立任务队列集群。

---

## 2.5 Windows 实际兼容性风险

T3 Code 在 Windows 上的处理量非常值得注意。跨平台 CLI 的主要成本集中在进程管理、权限和文件系统细节。

### A. CLI 启动与命令解析

源码：

```text
P/shared/src/shell.ts:160,482-483,801-803,1621-1693
S/process/windowsVerbatimSpawn.ts:35
```

核心符号：

```typescript
resolveSpawnCommand()
resolveWindowsPathExtensions()
```

实际处理：

- 依据 `PATH` 与 `PATHEXT` 确认真实可执行文件。
- `.js`、`.mjs`、`.cjs` 入口交给 Node 运行。
- `.cmd`、`.bat` 单独处理。
- 部分 npm shim 可以直接解析到底层可执行文件。
- Windows 路径参数需要同时考虑 `cmd.exe` 和目标进程的参数解析规则。
- PowerShell 重定向输出显式设置 UTF-8。

**V2 建议**：建立统一的 `ProcessSupervisor`，禁止每个 Adapter 自行拼接命令字符串。保存结构化 `executable + argv + cwd + env`。

### B. PTY 与 ConPTY

源码：

```text
S/terminal/NodePtyAdapter.ts:38-42,87-154,274-276,352-379
```

关键机制：

- `node-pty` 依赖外部原生模块。
- Windows PTY 存在异步初始化过程。
- 启动未完成时取消，需要处理尚未建立的内部连接。
- Windows 的进程终止方式与 POSIX 信号不同。
- ConPTY 需要额外处理终端环境变量。

**V2 首版优先使用结构化 stdio、JSON-RPC、ACP。**

只有 CLI 强制依赖交互式终端且无其他接口时，再考虑 PTY。

### C. 进程树与取消

源码：

```text
S/process/agentScope.ts:126-156
S/process/windowsJob.ts:95-96,128-193
S/process/SpawnWorker.ts:403-426
S/mcp/StdioMcp.ts:60
```

关键符号：

```typescript
windowsKillJob()
assignDescendants()
makeWindows()
```

T3 使用 Windows Job Object 跟踪进程树，通过 `AssignProcessToJobObject` 管理成员，并在停止时调用 `TerminateJobObject`。

部分进程执行路径还使用：

```text
taskkill.exe /pid <pid> /T /F
```

Job 创建或进程加入失败时，源码允许返回 `undefined`，说明该能力并非始终可用。

尤其值得关注：

```text
O/Adapters/CodexAdapter.ts:11634-11641
```

源码明确记录 Codex 的 `turn/interrupt` 可能留下仍在运行的命令，因此还需要追踪并结束关联后台终端。

**结论**：收到模型中断回执，不能证明底层写入进程已经停止。此问题直接决定写租约能否安全转移。

### D. 路径、长路径、符号链接与权限

| 风险 | 源码处理 |
|---|---|
| 中文路径与 PowerShell 输出 | `P/shared/src/shell.ts:482-483` |
| Git 超长路径 | `S/vcs/GitVcsDriver.ts:1303-1305`，使用 `core.longpaths=true` |
| 工作树路径长度 | `S/vcs/GitVcsDriverCore.ts:10923-10931`，限制名称前缀字节数 |
| Windows 大小写 | `S/workspace/workspaceLease.ts:65-72` |
| 符号链接别名 | `S/workspace/workspaceLease.ts:15-50` |
| 无开发者模式的链接权限 | `S/provider/Drivers/CodexHomeLayout.ts:277-302`，尝试 junction |
| 删除时识别真实工作树 | `S/vcs/worktreeRemoval.ts:293-345` |

V2 的工作区身份必须先规范化，尤其不能直接以用户传入的字符串作为写锁主键。

### E. Codex 多账号隔离

源码：

```text
S/provider/Drivers/CodexHomeLayout.ts:22-53,65-87,106-113
S/provider/Drivers/CodexDriver.ts:240-243
```

`resolveCodexHomeLayout()` 支持：

```typescript
"direct" | "authOverlay"
```

其中 `authOverlay` 会使用独立认证目录，但其 `continuationKey` 仍然可能指向共享 Home，并通过 `CODEX_SQLITE_HOME` 及目录链接共享部分原生状态。

**这对忆桥尤其重要。**

个人 Plus 与实验室 Pro 的严格隔离要求高于此类认证覆盖机制。忆桥必须明确区分：

```text
account_id
credential_scope
provider_home
native_session_store
memory_scope
outbound_policy
```

不能因为两个实例使用了不同认证文件，就认定其历史、会话、缓存和长期记忆已经隔离。

---

# 三、Orchestration V2 核心架构

## 3.1 整体模型

T3 当前实现可以概括为：

**命令驱动 + 领域事件 + 持久化投影 + 事务 Outbox + 异步执行器 + 有限重放。**

```mermaid
flowchart TD
    A[用户 / Agent / MCP / Workflow] --> B[Command]
    B --> C[ThreadManagementService]
    C --> D[OrchestratorV2]
    D --> E{命令已处理?}
    E -->|是| F[返回 Receipt / 已有结果]
    E -->|否| G[计算 Events 与 Effects]

    G --> H[EventSink]
    H --> I[(SQLite 原子事务)]

    I --> I1[Event Store]
    I --> I2[Projection Store]
    I --> I3[Command Receipts]
    I --> I4[Effect Outbox]

    I --> J[提交后发布]
    J --> K[WebSocket 订阅]
    J --> L[Reactors]
    I4 --> M[Effect Worker]
    M --> N[Provider Adapter]
    N --> O[ProviderEventIngestor]
    O --> H
```

### 核心模块职责

| 路径 | 核心符号 | 职责 |
|---|---|---|
| `O/Orchestrator.ts` | `OrchestratorV2`、`dispatchCommandWithReceipt` | 命令决策、状态校验、生成事件与待执行动作 |
| `O/EventSink.ts` | `EventSinkV2`、`commitCommand` | 原子提交和有序发布 |
| `O/EventStore.ts` | `EventStoreV2` | 编排事件存储接口 |
| `S/persistence/OrchestrationEventStore.ts` | `OrchestrationEventStore` | 实际事件 SQL 与订阅 |
| `O/ProjectionStore.ts` | `ProjectionStoreV2`、`applyStoredEvents` | 持久化读模型 |
| `O/CommandReceiptStore.ts` | `CommandReceiptStoreV2` | 命令幂等回执 |
| `O/EffectOutbox.ts` | `claimNext`、`reconcileAfterProcessLoss` | 待执行动作、领取和恢复 |
| `O/EffectWorker.ts` | `OrchestrationEffectExecutorV2` | 执行 Provider、检查点与清理动作 |
| `O/ProviderEventIngestor.ts` | `ProviderEventIngestorV2` | Provider 事件归一化 |
| `O/ProviderRuntimeRecoveryService.ts` | `reconcile`、`recover` | 服务重启后的状态对账 |

## 3.2 一条用户消息如何真正执行

### 第一步：入口生成命令

源码：

```text
S/ws.ts:3263-3296
O/ThreadMessageIntake.ts:141-278
O/ThreadManagementService.ts:982,2039
C/orchestrationV2.ts:3993-4040
```

主要命令为 `message.dispatch`。

其 `dispatchMode` 支持五种语义：

| 模式 | 含义 |
|---|---|
| `start_immediately` | 立即启动 |
| `defer_start` | 等待工作区等准备完成 |
| `steer_active` | 向当前运行中的 Agent 注入新指令 |
| `restart_active` | 中断并重新发起 |
| `queue_after_active` | 当前执行结束后排队运行 |

`O/CommandPolicy.ts:132-152` 会根据 Provider 能力重新判断。

例如，当前运行的是压缩指令，或者 Provider 不支持运行中引导和重启，则相应消息进入队列。

这套设计避免 UI 和调度器分别猜测不同 CLI 的能力。

### 第二步：判断命令是否已经处理

源码：

```text
O/Orchestrator.ts:19919-19959,20010-20053
```

核心函数：

```typescript
replayCommandReceipt()
dispatchCommandWithReceipt()
```

处理顺序：

1. 根据 `commandId` 查询历史回执。
2. 已拒绝的命令返回既有拒绝结果。
3. 已接受的命令检查关联线程是否一致。
4. 根据 `commandId` 查询仍然保留的事件。
5. 需要时恢复对应队列操作。

`S/persistence/OrchestrationCommandReceipts.ts:122-151` 使用：

```sql
ON CONFLICT(command_id) DO NOTHING
```

因此，即使两个请求同时通过前置查询，数据库约束仍能阻止重复占用同一命令号。

### 第三步：生成变更计划

源码：

```text
O/Orchestrator.ts:20225-20247
```

核心结构可以简化为：

```typescript
{
  commandId,
  threadId,
  commandType,
  acceptedAt,
  events: plan.events,
  effects: plan.effects
}
```

这里将业务状态变化与外部副作用分开。

例如：

```text
事件
    run.created
    message.updated
    provider-thread.updated

待执行动作
    provider-turn.start
    checkpoint.capture
```

### 第四步：一次事务提交全部状态

源码：

```text
O/EventSink.ts:434-469
O/EventSink.ts:1317-1333
O/EventSink.ts:1396-1437
```

核心调用链：

```typescript
commandReceipts.insertIfAbsent(...)
eventStore.append(...)
applyStoredEvents(...)
effectOutbox.enqueue(...)
commandReceipts.upsert(...)
```

最终由 `sql.withTransaction()` 包裹，并通过 `publishLane` 约束提交后的通知顺序。

这里解决了一个关键故障：

> 如果任务状态已经写入数据库，但系统在启动 Agent 前崩溃，重启后仍然可以从 Outbox 找回尚未执行的意图。

因此前端收到命令成功，仅代表服务器已经持久化接受该命令。Agent 完成、成果验证、检查点完成需要各自独立确认。

### 第五步：执行外部副作用

`O/EffectOutbox.ts:178-184` 定义四条执行通道。

| Lane | 典型工作 |
|---|---|
| `control` | 中断、响应审批、解除会话 |
| `turns` | 启动和继续 Agent |
| `titles` | 标题生成 |
| `housekeeping` | 检查点及资源清理 |

目的很明确：某个启动中的 CLI 卡死时，停止任务和清理任务仍有机会执行。

`claimNext` 位于 `O/EffectOutbox.ts:846-897`。

领取动作时更新：

```text
status → running
attempt_count → attempt_count + 1
lease_owner → workerId
```

后续完成、失败、重试均校验 `lease_owner`。

`EffectOutbox.ts:505-537` 还会检查同线程已有的运行中和更早待执行动作，并为标题、部分纯对话回滚等情况保留例外。

### 第六步：Provider 事件重新进入状态系统

源码：

```text
O/ProviderEventIngestor.ts:682-945
O/RunExecutionService.ts:1016-1089,1208-1242
```

Provider 原生事件会被转换为：

```text
provider_session.updated
provider_thread.updated
provider_turn.updated
node.updated
subagent.updated
message.updated
turn_item.updated
runtime_request.updated
plan.updated
turn.terminal
```

`RunExecutionService` 收到终态后更新 Attempt、Run、执行节点和 ProviderThread，并安排后续 `checkpoint.capture`。

**模型结束与文件检查点完成是两个独立时刻。**

桌宠设计尤其应该借鉴这一点，避免模型已经结束但 Git 仍在快照时继续显示“正在思考”。

---

## 3.3 Thread、Run、Attempt、Session、Turn 状态机

T3 细分了多个生命周期对象。

```text
AppThread
  ├── Run 1
  │     ├── Attempt 1
  │     └── Attempt 2
  ├── Run 2
  ├── ProviderThread A
  │     └── ProviderTurn
  └── ProviderThread B
        └── ProviderTurn

ProviderSession
  └── 可承载一个或多个 ProviderThread
```

| 对象 | 语义 | 精确源码 |
|---|---|---|
| `OrchestrationV2AppThread` | 用户看到的逻辑会话 | `C/orchestrationV2.ts:613-713` |
| `OrchestrationV2Run` | 一次用户或代理请求对应的逻辑执行 | `:975-1002` |
| `OrchestrationV2RunAttempt` | 某次实际执行尝试 | `:1036-1060` |
| `OrchestrationV2ProviderSession` | 运行时 Provider 会话 | `:1295-1322` |
| `OrchestrationV2ProviderThread` | Provider 原生对话映射 | `:1467-1502` |
| `OrchestrationV2ProviderTurn` | Provider 原生执行轮次 | `:1575-1600` |
| `OrchestrationV2RuntimeRequest` | 审批、问题或权限请求 | `:1639-1661` |

### Run 状态

`C/orchestrationV2.ts:850-861`

```mermaid
stateDiagram-v2
    [*] --> preparing
    [*] --> queued
    [*] --> starting

    preparing --> starting
    preparing --> failed
    queued --> starting
    queued --> cancelled

    starting --> running
    starting --> failed
    running --> waiting
    waiting --> running

    running --> completed
    running --> failed
    running --> interrupted
    waiting --> cancelled

    completed --> rolled_back
```

上图表示主要状态关系，省略异常恢复和部分取消路径。

### 其他对象的状态集合

| 对象 | 状态 |
|---|---|
| RunAttempt | `pending / running / completed / interrupted / failed / cancelled / superseded` |
| ProviderSession | `starting / ready / running / waiting / stopped / error` |
| ProviderThread | `not_loaded / idle / active / archived / closed / error` |
| ProviderTurn | `pending / running / completed / interrupted / failed / cancelled` |
| RuntimeRequest | `pending / resolved / expired / cancelled` |

### 为什么必须区分 Run 和 Attempt

例如：

```text
任务：完成某项代码修改

Run #1
  Attempt #1：Codex，额度耗尽
  Attempt #2：Claude，接班完成
```

对用户而言仍然是同一个工作目标。每个 Attempt 则需要独立记录实际模型、输入、执行结果、费用信息和失败原因。

T3 的部分恢复逻辑还会建立有关联关系的新 Run，例如：

```typescript
restartContinuationOfRunId
manualContinuationOfRunId
usageLimitContinuationOfRunId
```

MemoBridge 可以简化为一个稳定的 `Task` 和多个 `Attempt`，保留明确的续跑关联。

---

## 3.4 CQRS、Projection 与 Reactor

### 持久化投影

`O/ProjectionStore.ts:4608` 的 `applyStoredEvents()` 负责应用事件。

持久化表包含：

```text
orchestration_v2_projection_threads
orchestration_v2_projection_runs
orchestration_v2_projection_messages
orchestration_v2_projection_turn_items
orchestration_v2_projection_nodes
orchestration_v2_projection_context_transfers
orchestration_v2_projection_metadata
```

查询历史、列表和任务状态主要读取这些投影。

### Reactor

T3 中已经有多种针对领域事件的反应器。

```text
O/DelegatedTaskQuestionReactor.ts
O/PullRequestSyncReactor.ts
O/PullRequestWatchReactor.ts
```

以 `DelegatedTaskQuestionReactor.ts:99-134,188-223` 为例：

1. 监听子任务事件。
2. 检测尚未回答的 `user_input`。
3. 确认父子任务关系。
4. 唤醒协调者。
5. 父 Agent 根据已有授权和用户需求回答，必要时向用户提问。

这与忆桥未来的后台管家、任务异常接班和桌宠状态推送天然契合。

### 一个重要修正

T3 的事件日志存在清理机制。

```text
O/ProjectionMaintenance.ts:70-71
O/ProjectionMaintenance.ts:841-875
```

当前定义：

```typescript
const RETAINED_EVENT_HISTORY = Duration.days(1);
```

`pruneEventStore()` 结合投影进度和清理标记，分批清理已经应用的旧事件。

因此当前实现不能保证永久保留所有事件并从零重建全部历史。

另有 `O/StepRetention.ts:135-158`，在相应设置生效时删除旧工具步骤与执行节点。

**MemoBridge 应采用分层保留策略。**

| 数据 | 建议 |
|---|---|
| 流式输出、进度事件 | 短期保留 |
| 任务状态投影 | 长期保留 |
| 命令幂等回执 | 至少覆盖允许的重试期限 |
| 权限提升和审批 | 持久审计 |
| 成果证据、关键交接 | 长期保留 |
| 长期记忆变更历史 | 按现有版本治理机制保留 |

---

## 3.5 断线重连与进程崩溃恢复

应当严格区分三种故障。

### A. 客户端断线

源码：

```text
O/ThreadStream.ts:31-39,91-145
S/ws.ts:1719-1779
P/client-runtime/src/state/environmentThreads.ts:1895
```

客户端保存 `afterSequence`。

服务器记录 `highWater`，并通过 `decideThreadResume()` 决定返回增量还是当前快照。

当前线程流的主要限制：

```text
最大重放事件数    128
最大编码字节数    1 MiB
```

超过限制、客户端游标异常或事件已被清理时，转为有界快照与历史分页。

### B. 服务端进程重启

源码：

```text
O/EffectOutbox.ts:154-176,810-839
O/ProviderRuntimeRecoveryService.ts:233-285,1288-1411
```

T3 将副作用分为两类。

| 恢复策略 | 示例 |
|---|---|
| 允许重新排队 | `checkpoint.capture`、`provider-runtime.continue`、附件清理、子任务停止 |
| 旧进程消失后取消 | `provider-turn.start`、`provider-turn.interrupt`、`provider-turn.steer`、`runtime-request.respond` |

`reconcileAfterProcessLoss()` 分别执行取消和重新排队。

它不会简单地把所有 `running` 改回 `pending`。

### C. 原生 Agent 状态不确定

`ProviderRuntimeRecoveryService.rewindUnacceptedRuns()` 会检查 Attempt 是否实际获得过 ProviderTurn，区分尚未确认启动与已经进入原生执行的任务。

`O/RestartContinuation.ts:241-269` 还会检查：

- 是否已有更新的 Run。
- Provider 是否已经变化。
- 是否进入反复崩溃续跑循环。

当前代码限制为五分钟观察窗口内最多三次相关续跑链级别。

此外，丢失的原生审批回调不能直接恢复。部分已经持久化的问题可以转换为新消息继续回答。

### 对忆桥的核心启示

V2 应当明确具备：

```text
confirmed     已确认
not_started   确认未执行
uncertain     执行结果未知
```

尤其是涉及 Git 提交、文件修改、外部发布、消息发送的操作，`uncertain` 状态必须先对账，再决定是否重试。

---

## 3.6 T3 如何避免并发写冲突

答案是多层控制，每层的保护范围不同。

| 机制 | 源码 | 保护范围 |
|---|---|---|
| 线程级锁 | `O/ThreadCommandExecutor.ts:8-30` | 同一逻辑线程的命令决策 |
| 多线程操作锁 | `O/Orchestrator.ts:20457-20546` | Fork、删除、级联动作等 |
| 命令唯一约束 | `S/persistence/OrchestrationCommandReceipts.ts:146` | 重复命令 |
| 条件更新 | `O/EventSink.ts:191-234,1034,1115-1176` | 过期 Attempt 和过期投影覆盖 |
| Worker 领取 | `O/EffectOutbox.ts:846-897` | 多 Worker 重复领取 |
| Workspace Lease | `S/workspace/workspaceLease.ts` | 工作区准备、Git 操作、恢复和删除 |
| Git 分支创建锁 | `S/vcs/GitVcsDriverCore.ts:2126-2130,10994` | 同仓库同分支创建冲突 |

`RunExecutionService.ts:1241-1242,2166-2167` 传递：

```typescript
activeAttemptId
expectedStatus
expectedLastRunOrdinal
```

防止旧执行在新执行接管后把状态覆盖回去。

### 最重要的边界证据

`O/ProviderTurnStartService.ts:3978-3979`

> Only startup holds it; the provider turn runs after it is released.

`4037-4064` 的真实代码也证明，启动阶段获得 `withTurnStartReservation()` 和 `withTurnStartLeases()`，随后释放，再运行 ProviderTurn。

**T3 的这些锁不能直接提供忆桥所要求的全执行周期串行写保证。**

这是 MemoBridge V2 必须自研的核心能力之一。

---

# 四、统一 Provider Adapter 与 ACP

## 4.1 实际支持的 Provider

权威注册表：

```text
S/provider/builtInDrivers.ts:33-45
```

当前注册以下 11 类驱动。

| Provider | 实际接入机制 | 核心源码 |
|---|---|---|
| Codex | Codex App Server、stdio RPC | `O/Adapters/CodexAdapter.ts`、`P/effect-codex-app-server/src/client.ts` |
| Claude Code | Claude Agent SDK、CLI 子进程 | `O/Adapters/ClaudeAdapter.ts` |
| Cursor / Grok Build | `@cursor/sdk` 本地 Agent SDK | `P/provider-cursor/src/server/CursorAgentSdk.ts:11-30` |
| fx | ACP | `P/provider-fx/src/server/acpSupport.ts:323-342` |
| OpenCode | SDK/SSE，并区分新旧版本协议 | `P/provider-opencode/src/server/driver.ts:424-430` |
| GitHub Copilot | `@microsoft/copilot-sdk` | `P/provider-copilot/src/server/sdk.ts:1-29` |
| Antigravity | `agy acp` 与专用扩展 | `O/Adapters/AntigravityAdapter.ts:189-451` |
| Kiro | ACP | `P/provider-kiro/src/server/acpSupport.ts:28` |
| Pi | CLI RPC | `P/provider-pi/src/server/rpc.ts:221-229` |
| Muse Code | `@muse-code/sdk`、MSP | `P/provider-muse/src/server/sdk.ts:7-11` |
| ACP Registry | 注册表和本地 ACP Agent | `P/provider-acp-registry/src/server/adapter.ts:207` |

还有几个需要特别说明的事实。

### Gemini CLI

当前注册表中没有独立的 `GeminiDriver`。

通用 ACP 实现明确处理 Gemini CLI 的模式兼容：

```text
P/provider-acp/src/server/AcpSessionRuntime.ts:1638-1651
```

Registry 测试也包含 Gemini CLI 包的配置：

```text
P/provider-acp-registry/src/server/AcpRegistrySupport.test.ts:1514-1527
```

因此应将其归为 ACP 接入候选，不能把相应兼容代码直接视为当前机器已验证可运行。

### DSH / DeepSeek Harness

这是对忆桥非常有价值的发现。

```text
P/provider-acp-registry/src/server/probe.ts:480-509,528-536
```

函数：

```typescript
isolateDeepSeekProbeHistory()
```

专门识别：

```text
dsh
dsh.cmd
dsh.exe
```

以及 `acp`、`--profile=acp`、`--profile acp` 等启动参数。

源码指出 DeepSeek Harness 在尚未发送提示词时，`session/new` 就可能持久化会话，而且没有声明删除会话能力。

T3 在探测时使用临时历史目录和配置补丁隔离探测副作用。

**这说明忆桥针对 DSH 的 ACP 接入具有很好的现成参考。也说明“能力探测”本身可能产生真实业务数据。**

### WorkBuddy

在本次核对的内置驱动、Provider 适配器及 ACP 注册表实现中，未发现 WorkBuddy 专用驱动。

因此 V2 应保留已有 WorkBuddy CLI 适配，独立验证其结构化输出、续跑和权限边界。

### Grok Build

当前源码的 `CURSOR_DRIVER_KIND` 显示名称为 Grok Build：

```text
C/model.ts:210-222
P/provider-cursor/src/server/driver.ts:53-82
```

`S/provider/ProviderInstanceRegistry.ts:337-338` 还明确标记旧 Grok ACP 集成已退役。

这说明仅根据产品展示名判断底层协议容易出错。

---

## 4.2 Provider 抽象的四层结构

```mermaid
flowchart TD
    D[ProviderDriver 驱动定义]
    I[ProviderInstance 具体实例]
    A[ProviderAdapter 执行适配器]
    R[ProviderAdapterSessionRuntime 运行会话]

    D --> I
    I --> A
    A --> R
    R --> N[CLI / SDK / ACP 原生协议]
```

### 第一层：ProviderDriver

源码：

```text
P/provider-core/src/server/driver.ts:129-155
```

核心接口：

```typescript
interface ProviderDriver<Config, R, UsageR> {
  driverKind
  metadata
  configSchema
  defaultConfig()
  create(input)
  usage?
}
```

驱动负责定义平台类型、配置格式、实例创建和可选的用量读取能力。

### 第二层：ProviderInstance

源码：

```text
P/provider-core/src/server/driver.ts:48-68
S/provider/ProviderInstanceRegistry.ts:39-72,516-575
```

对象包含：

```typescript
instanceId
driverKind
continuationIdentity
enabled
snapshot
snapshotForCwd?
runtimeModeLimitsForCwd?
```

同一个驱动可创建多个独立实例。

例如：

```text
codex.personal
codex.lab
claude.personal
antigravity.primary
dsh.local
```

实例拥有独立配置与运行时状态。

### 第三层：ProviderAdapter

源码：

```text
P/provider-core/src/server/ProviderAdapter.ts:1161-1202
O/ProviderAdapterRegistry.ts:45-76
```

核心接口包含：

```typescript
getCapabilities()
planSelectionTransition()
openSession()
```

负责回答：

- 当前 Provider 能做什么。
- 变更模型是否需要重启。
- 能否原生恢复会话。
- 是否应该创建新的会话并进行上下文交接。

### 第四层：ProviderAdapterSessionRuntime

源码：

```text
P/provider-core/src/server/ProviderAdapter.ts:901-1150
```

主要能力：

| 方法 | 用途 |
|---|---|
| `events` | 流式事件 |
| `ensureThread()` | 创建或确保原生线程存在 |
| `resumeThread()` | 恢复原生线程 |
| `startTurn()` | 启动执行 |
| `resumeTurn()` | 可选的轮次恢复 |
| `steerTurn()` | 运行中引导 |
| `interruptTurn()` | 中断 |
| `respondToRuntimeRequest()` | 响应权限或问题 |
| `injectHistory()` | 可选历史注入 |
| `compactThread()` | 压缩上下文 |
| `applyModelSelection()` | 应用模型配置 |
| `rollbackThread()` | 回滚 |
| `forkThread()` | 分叉 |
| `readThreadSnapshot()` | 原生状态读取 |

这套接口最值得借鉴的是能力声明和降级处理。

V2 无需一次性实现全部方法。

---

## 4.3 Codex 的真实接入方式

相关源码：

```text
S/provider/codexLaunchArgs.ts:19-27
P/effect-codex-app-server/src/client.ts:101-317
O/Adapters/CodexAdapter.ts
```

T3 主要通过：

```text
codex app-server
```

与 Codex 进行结构化通信。

涉及的方法包括：

| RPC | 源码 |
|---|---|
| `thread/resume` | `CodexAdapter.ts:4841,9390` |
| `turn/start` | `:9657` |
| `turn/interrupt` | `:11181` |
| `account/rateLimits/read` | `:6493` |
| `account/rateLimits/updated` | `:6457` |
| `item/commandExecution/requestApproval` | `:7490` |
| `item/fileChange/requestApproval` | `:7573` |
| `item/permissions/requestApproval` | `:7646` |

推理档位由 `codexReasoningEffort()` 配合 `ModelSelection` 编译。

```text
O/Adapters/CodexAdapter.ts:989-991,1035-1100,9549
```

### 对忆桥的建议

现有 Codex CLI 调用路径继续保留，作为简单任务与兼容回退通道。

若 V2 要实现下面这些能力，应优先验证 Codex App Server：

- 真实审批拦截。
- 运行中追加指令。
- 原生会话继续。
- 工具调用状态。
- 模型及推理档位。
- 额度感知。
- 可靠的运行事件。

它比解析终端文本更加适合作为长期协作底座。

---

## 4.4 Claude Code 的真实接入方式

源码：

```text
O/Adapters/ClaudeAdapter.ts:97-101
O/Adapters/ClaudeAdapter.ts:2178-2237
O/Adapters/ClaudeAdapter.ts:2659
O/Adapters/ClaudeAdapter.ts:3121-3204
```

Claude Adapter 通过 SDK 管理查询运行时，并保留对 CLI 子进程的控制。

核心参数包括：

```typescript
resume
permissionMode
canUseTool
effort
spawnClaudeCodeProcess
```

取消通过：

```typescript
queryRuntime.interrupt()
```

即使运行在宽权限模式，T3 仍有意保留 `canUseTool` 的安装，用于处理用户提问和特殊审批规则。

这种设计表明，统一 Adapter 可以共享生命周期协议，同时让不同 Provider 保留各自的特殊能力。

---

## 4.5 ACP 的真正职责

核心实现：

```text
P/effect-acp/src/
P/provider-acp/src/server/AcpSessionRuntime.ts
P/provider-acp/src/server/adapter.ts
P/provider-acp-registry/src/server/
```

### ACP 生命周期

| 阶段 | 方法 | 源码位置 |
|---|---|---|
| 启动进程 | `AcpSessionRuntime.make()` | `AcpSessionRuntime.ts:346,506-538` |
| 能力协商 | `initialize` | `:930-968` |
| 恢复历史 | `session/load` | `:832-855` |
| 恢复会话 | `session/resume` | `:1094-1102` |
| 新建会话 | `session/new` | `:1112-1114` |
| 发送任务 | `session/prompt` | `:1561-1615` |
| 取消 | `session/cancel` | `:1244-1317` |
| 修改模式 | `session/set_mode` | `:1638-1651` |
| 修改模型 | `session/set_model` | `:1672` |

通用 Adapter 负责继续转换：

```text
session/update
session/request_permission
工具调用
用户问题
文件变更
终态
```

对应：

```text
P/provider-acp/src/server/adapter.ts:4631,8438-8660,9191-9330,10959-10980
```

### 为什么还要有专用 Antigravity Adapter

`O/Adapters/AntigravityAdapter.ts:189` 的 `makeAntigravityAcpAdapterFlavor()` 对通用 ACP 层进行定制。

其中有一个典型兼容性问题：

```text
O/Adapters/AntigravityAdapter.ts:447
S/provider/acp/AntigravityAcpSupport.ts:91
```

特定版本的 `agy acp` 可以将运行中新收到的提示视为引导，而取消并重启可能导致原生子 Agent 被终止。

因此不能假定所有 ACP Agent 的取消、续跑、工具权限和并发语义相同。

### MCP 与 ACP 的分工

| 能力 | MCP | ACP |
|---|---|---|
| Agent 调用外部工具 | 核心用途 | 可配合提供 |
| Agent 读取忆桥记忆 | 适合 | 可通过 MCP 配合 |
| Agent 请求任务委派 | 适合 | 可由 Agent 调用 MCP 工具 |
| 宿主启动和控制 Agent | 取决于宿主公开的工具 | 核心用途 |
| 流式模型事件 | 取决于服务实现 | 原生协议能力 |
| 会话恢复 | 依赖具体服务 | 需检查 Agent 能力 |
| 审批和取消 | 依赖具体工具设计 | 有对应协议机制 |

**V2 应使用 MCP 作为协作能力入口，ACP 或各平台原生结构化接口作为执行通道。**

不需要强制所有平台转换为 ACP。

---

# 五、动态额度、权重路由与接班机制

这是本次调研中最容易被低估的一部分。

T3 Code 已经具备四套不同层面的调度能力。

## 5.1 Provider 健康与能力过滤

源码：

```text
S/mcp/OrchestratorMcpService.ts:574-599
S/mcp/OrchestratorMcpService.ts:2181-2253
```

`providerConstraints()` 检查：

- 是否注册 V2 Adapter。
- Provider 是否可用。
- 实例是否启用。
- 是否已安装。
- Provider 状态是否为错误。
- 是否已认证。

当委派仅指定 `driverKind` 时，`resolveTarget()` 会：

1. 查找匹配驱动的实例。
2. 排除不可用实例。
3. 优先选择父线程继承的实例。
4. 按候选顺序检查项目是否允许使用。
5. 选择第一个合格实例。

这已经包含动态健康过滤与继承偏好，但该函数没有实现综合额度、成本、能力和历史表现的加权最优选择。

## 5.2 原生额度采集

源码：

```text
S/provider/builtInDrivers.ts:47-68
S/provider/CodexProvider.ts:1052-1149
S/provider/codexUsageLimits.ts:117-209
S/provider/ProviderRegistry.ts:155-157,1697
S/usage/UsageLimitSources.ts:197-250,429-468
C/providerUsageLimits.ts:13-77
```

当前内置用量读取驱动包括：

```text
Claude
Codex
Pi
Copilot
OpenCode
Muse
Antigravity
Cursor
```

各平台的实际额度能力仍有差异。

Codex 还可以通过模型执行期间的 `account/rateLimits/updated` 推送更新额度，并检查当前登录身份，避免旧账号事件污染新账号状态。

需要注意一个源码陷阱：

```text
S/provider/ProviderUsageLimitsIngestion.ts:1-3
```

当前文件仅导出 `Layer.empty`。真正的额度采集与应用逻辑分布在 Provider、Adapter、Registry 和 Usage 服务中。

因此不能依据模块名推断功能完成度。

## 5.3 默认模型耗尽后的自动回退

源码：

```text
P/shared/src/usageLimits.ts:57-153
P/shared/src/usageLimits.ts:156-193
```

核心函数：

```typescript
exhaustedUsageWindow()
resolveNewThreadModelSelection()
```

实际判断包括：

- 使用比例达到 100%。
- 不允许超额使用。
- 对应窗口尚未重置。
- 窗口确实覆盖所选模型或上游 Provider。
- 存在已配置的备用模型。
- 备用实例已安装、可用且没有耗尽。
- 项目允许使用该备用实例。

不同 Provider 的额度窗口还有专门处理。

例如 Antigravity 会区分 Gemini 与第三方模型额度池，Cursor 会区分 API 和 Auto 等窗口。

两个非常重要的限制：

1. 用户明确选择模型时，不自动替换用户指定的选择。
2. 主要用于新线程的默认模型解析。

真实调用点：

```text
S/mcp/toolkits/project/handlers.ts:636-651
S/workflows/WorkflowAgentThreads.ts:210-212
apps/web/src/components/ChatView.tsx:1094
apps/mobile/src/features/threads/new-task-flow-provider.tsx:495
apps/mobile-nitro/src/state/newChat.ts:335
```

## 5.4 委派任务的动态限流

### 核心参考文件

```text
O/DelegateLaunches.ts
```

这是建议忆桥重点精读的模块。

核心参数：

```typescript
const OBSERVATION_MS = 30_000;
const MAX_RECOVERY_WINDOW = 24;
const BACKOFF_MS = 2_000;
```

源码位置：`DelegateLaunches.ts:28-32`。

### 第一层：识别真实额度共同体

`accountKey()` 位于 `:400-417`。

它结合 Provider 实例、认证绑定和 `usageLimitKey` 识别共享额度关系。

这解决了一个实际问题：

> 如果三个不同 Provider 实例背后使用同一个账号，分别调度会错误地将一份额度计算为三份。

OpenCode 上游凭证池还会按模型路径单独划分。

### 第二层：压力状态机

`transition()` 位于 `:99-138`。

```mermaid
stateDiagram-v2
    [*] --> healthy
    healthy --> probing: 初次探测
    probing --> healthy: 额度开放
    healthy --> recovering: 429或额度限制
    probing --> recovering: 拒绝启动
    recovering --> recovering: 降速或逐步恢复
    recovering --> healthy: 成功观察达到恢复条件
```

设计包括：

- 识别限流错误和重试时间。
- 记录近期启动次数。
- 限流后动态降低允许的启动窗口。
- 为前台请求保留空间。
- 同一观察窗口内重复错误主要延长阻塞期限。
- 成功后逐步放大窗口。
- 账号重新登录或额度恢复后重新判断。

这里的 `24` 是恢复状态的窗口参数，不能理解成所有账号的固定并发上限。

### 第三层：公平调度

`nextJob()` 位于 `:328-348`。

它会：

- 跳过正在等待同一 checkout 的任务。
- 跳过模型额度被阻塞的任务。
- 优先处理需要恢复其原有队列位置的任务。
- 在不同父线程之间进行相对公平的选择。

### 第四层：启动与执行分离

```text
O/DelegateLaunches.ts:644-733,769-875,956-969
O/ProviderTurnStartService.ts:3982-4007
O/RunExecutionService.ts:2197,2463,2892
```

核心接口：

```typescript
quotaBlocks
acquire()
accepted()
observe()
finish()
```

它控制的是启动准入和近期压力，并没有让等待子任务的父 Agent 长时间占用一个启动许可。

这非常适合多智能体协作，否则容易出现所有执行资源都被等待子任务的父任务占满的问题。

## 5.5 额度重置后自动续跑

源码：

```text
O/usageLimitRecovery.ts:8-77
O/UsageLimitRecoveryWorker.ts:50-66
O/Orchestrator.ts:8972-9004
```

`limitRecoveryCommand()` 检查：

- 任务确实因 `usage_limit` 失败。
- 存在可信的重置时间。
- 线程没有归档或终止。
- 没有待处理的运行请求。
- 自动恢复已启用。
- 当前任务仍与登记的恢复对象相符。

到期时生成带稳定命令号的：

```typescript
{
  type: "message.dispatch",
  usageLimitContinuationOfRunId: ...,
  dispatchMode: { type: "start_immediately" }
}
```

这是等待原平台恢复后继续执行的机制。

## 5.6 机器级权重负载均衡

另一个独立模块：

```text
P/client-runtime/src/load-balancing.ts:4-46
apps/web/src/hooks/useLoadBalancedEnvironment.ts:45-77
C/settings.ts:484-485
```

`chooseLoadBalancedEnvironment()` 的真实评分公式：

\[
Score =
Weight \times CPUCount \times
(1-CPUUtilization)\times
\frac{AvailableMemory}{TotalMemory}
\]

附加过滤：

- 权重必须为正。
- 资源采样不能超过 15 秒。
- CPU 占用低于 95%。
- 可用内存超过 5%。
- 优先考虑持续在线的环境。

该算法选择的是运行环境，属于机器资源调度。

## 5.7 对动态路由能力的最终判定

| 能力 | T3 当前实现 |
|---|---|
| 静态 Provider 选择 | 支持 |
| 项目级 Provider 启用与禁用 | 支持 |
| 动态健康检查 | 支持 |
| 额度窗口识别 | 支持，依赖平台 |
| 默认模型耗尽后回退 | 支持 |
| 按账号动态限流 | 支持 |
| 按模型阻塞与恢复 | 支持 |
| 父任务之间公平准入 | 支持 |
| 重置后自动续跑 | 支持 |
| 机器级资源权重路由 | 支持 |
| 面向任意任务的多 Provider 综合评分 | 本次核对的运行路径中未发现完整实现 |
| 根据任务类型、质量历史、预算自主选择专家 | 未发现统一实现 |
| 任意平台基于任务所有权自动接管写入 | 尚不能提供该保证 |

**忆桥 V2 应组合这些已有模式，进一步实现任务级路由决策。**

---

# 六、跨平台任务委派、权限分级与审批

## 6.1 T3 已经支持真正的 Agent-to-Agent 委派

核心源码：

```text
S/mcp/toolkits/orchestrator/tools.ts:86-157
S/mcp/OrchestratorMcpService.ts:3537-3778
O/Orchestrator.ts:11968-12215
```

实际提供的 MCP 能力包括：

| 工具 | 用途 |
|---|---|
| `orchestrator_capabilities` | 获取可用 Provider、模型、选项和运行模式 |
| `delegate_task` | 创建代理子任务 |
| `task_status` | 查看子任务进度及成果 |
| `task_cancel` | 取消子任务 |
| `create_threads` | 创建顶层并行线程 |
| `t3_thread_launch` | 创建指定工作区的新线程 |
| `t3_thread_send` | 向已有线程发送任务 |
| `t3_thread_wait` | 等待执行结果 |
| `t3_thread_interrupt` | 中断执行 |
| `t3_pending_request` | 获取和处理允许响应的问题 |
| `t3_thread_transfer` | Fork、上下文回传 |
| `schedule_task` | 定时任务 |

### 真实委派链路

```mermaid
sequenceDiagram
    participant A as 父 Agent
    participant M as T3 MCP
    participant O as Orchestrator
    participant B as 子 Agent
    participant DB as SQLite

    A->>M: delegate_task
    M->>M: 验证调用者、能力、权限、目标
    M->>O: delegated_task.request
    O->>DB: 创建子线程、任务节点和 Run
    O->>B: 启动目标 Provider
    B-->>O: 流式执行事件
    O->>DB: 持久化结果
    O-->>A: 异步唤醒或等待返回
    A->>M: task_status
    M->>DB: 确认成果已送达
```

### 委派时执行了哪些校验

`OrchestratorMcpService.ts:3558-3605` 负责：

1. 本地任务必须属于父线程所在项目。
2. 父线程必须有有效运行或符合条件的后台子任务。
3. 当前 ProviderSession 必须拥有该父任务。
4. 根据 `clientRequestId` 派生稳定命令号。
5. 检查模型、实例、项目授权和运行权限。

`O/Orchestrator.ts:11980-12013` 再次校验父 Run 是否有效、是否正在停止、父节点是否归属于该 Run。

这是典型的入口检查加执行决策复核。

### 子 Agent 是否继承整个父对话

默认不会。

`O/Orchestrator.ts:12169-12183` 创建子任务时使用：

```typescript
text: command.task
attachments: []
```

明确的任务包成为子 Agent 的起始输入。

这对忆桥很有价值，尤其适合独立二审和防止无关记忆污染。

### 同步等待与异步唤醒

`S/mcp/OrchestratorMcpService.ts:3711-3714`：

```typescript
completionWake:
  input.mode === "wait" ? "settled_only" : "always"
```

同文件 `:2677-2688` 还处理等待超时、调用被取消后的唤醒策略升级。

这使父 Agent 可以继续其他工作，并在子任务完成后收到通知。

### 成果送达确认

`C/orchestrationV2.ts:873-879`：

```text
pending
claimed
acknowledged
delivered
disposed
```

`OrchestratorMcpService.ts:2593-2615,3760-3762` 证明 `task_status` 在读取终态成果时，还可能派发：

```text
delegated_task.completion-delivery.acknowledge
```

**这意味着查询状态和确认消费在 T3 的部分接口上具有不同于普通只读查询的语义。**

忆桥建议拆开：

```text
task_get
task_result_read
task_result_ack
```

避免桌宠或管理面板读取任务状态时意外消费成果。

---

## 6.2 跨机器委派

源码：

```text
S/peer/RemoteDelegation.ts
S/mcp/OrchestratorMcpService.ts:3541-3556
```

关键符号：

```typescript
RemoteDelegation.delegate
resolveRemoteProject
resolveRemoteInstance
followOnce
recoverParent
cancel
```

当 `target.environmentId` 指向其他已连接环境时，T3 将目标任务作为普通线程在远端启动。

`RemoteDelegation.ts:379-396` 实际调用远端：

```text
t3_thread_launch
```

并携带可重试的 `clientRequestId`。

远端跟踪、问题同步、失败恢复分别见：

```text
RemoteDelegation.ts:907
RemoteDelegation.ts:1036
RemoteDelegation.ts:1274
RemoteDelegation.ts:1378
```

T3 的现有实现已经具备相当完整的跨机器协作基础。

但其父子关系仍然依附于 T3 编排环境中的线程和运行实例。

---

## 6.3 一个直接决定路线③能否落地的限制

**外部 MemoBridge MCP 客户端不能直接假定自己可以调用 T3 的 `delegate_task`。**

源码：

```text
S/mcp/toolkits/orchestrator/tools.ts:100-112
S/mcp/McpInvocationContext.ts:233-240
S/mcp/McpToolAccess.ts:169-189
S/mcp/OrchestratorMcpService.ts:3558-3578
```

`delegate_task` 注册时明确带有：

```typescript
McpInvocationContext.hiddenFromOutsideClients
```

执行时还要求合法的 T3 Thread Scope。

但外部授权客户端可以使用适合其身份的线程工具。

```text
S/mcp/toolkits/project/tools.ts:196-236
S/mcp/toolkits/project/handlers.ts:351-385,597-651,771
```

其中 `t3_thread_launch` 支持：

- 指定项目或 Scratch。
- 模型选择。
- 运行模式。
- 工作区策略。
- 初始消息。
- 结构化输出 Schema。
- 客户端幂等请求号。

因此推荐两条接入路径：

```text
路径 A

T3 内部 Agent
    → MemoBridge MCP
    → 记忆、委派申请、成果提交

路径 B

MemoBridge
    → T3 授权 MCP 客户端
    → t3_thread_launch
    → t3_thread_wait / read
    → 获取成果
```

如果需要 T3 内部进一步拆分子任务，由具备对应权限的 T3 内部协调 Agent 调用 `delegate_task`。

---

## 6.4 权限模型

### 四档运行模式

`C/providerPolicy.ts:25-46`：

```typescript
"approval-required"
"auto-accept-edits"
"auto"
"full-access"
```

权限等级：

```text
approval-required    0
auto-accept-edits    1
auto                 2
full-access          3
```

另有独立的交互模式：

```text
default
plan
```

需要注意，当前仓库的 `DEFAULT_RUNTIME_MODE` 为 `full-access`。

`C/settings.ts:1626-1628` 继承该默认值。

**忆桥不应直接继承这个默认选择。** 作为横跨个人记忆、网页接力、多个账号与文件系统的调度系统，V2 更适合默认只读或受控写入。

### Codex 权限映射

`O/Adapters/CodexAdapter.ts:870-940`

| T3 运行模式 | Codex 审批策略 | Sandbox | 审批者 |
|---|---|---|---|
| `approval-required` | `untrusted` | `readOnly` | 用户 |
| `auto-accept-edits` | `on-request` | `workspaceWrite` | 用户 |
| `auto` | `on-request` | `workspaceWrite` | `auto_review` |
| `full-access` | granular 细分配置 | `dangerFullAccess` | 保留特定用户交互 |

宽权限模式仍保留部分 MCP 交互审批。因此不能简单将全权模式转换成 `approvalPolicy=never`。

### Claude 权限映射

`O/Adapters/ClaudeAdapter.ts:4424-4470`

| 场景 | Claude 权限模式 |
|---|---|
| 计划模式 | `plan` |
| 普通审批 | `default` |
| 自动编辑 | `acceptEdits` |
| 自动处理 | `auto` |
| 全权 | `bypassPermissions` |
| 特定只读策略 | `dontAsk` |

实际结果还会受到 Sandbox 覆盖和 Provider 当前支持能力影响。

### ACP 工具调用拦截

```text
P/provider-acp/src/server/clientPolicy.ts:117-167,257-317
```

核心函数：

```typescript
acpPermissionDisposition()
acpOperationDisposition()
acpChangedPathsOfToolCall()
acpMutationStaysInWorkspace()
```

将工具请求归为：

```text
allow
ask
deny
```

在工作区写入策略下，会检查文件操作类型及目标路径。对于无法判定是否安全的修改，特定策略会拒绝或要求审批。

但这种机制只能控制经过 ACP 客户端相应授权路径的操作。

**Agent 自行启动的本地进程是否受限，还取决于 CLI 的原生沙箱、操作系统权限和实际工具实现。**

---

## 6.5 子任务不能自行提升权限

源码：

```text
S/mcp/delegatedTaskModes.ts:15-94
O/RuntimePolicy.ts:80-108
O/Orchestrator.ts:20045-20053
```

`resolveRuntimeMode()` 实现以下规则：

1. 子任务请求权限不能高于父任务。
2. 继承的权限在目标 Provider 不支持时向下匹配。
3. 明确请求不支持的权限时拒绝。
4. 服务端再检查组织策略上限。

MCP 外部客户端也有单独的权限上限。

```text
S/mcp/McpInvocationContext.ts:64-69,115-151
S/mcp/McpToolAccess.ts:126-131
```

其中：

```text
T3-Mode-Limit
```

允许请求进一步收窄已经获得的授权。

### 忆桥建议采用权限交集

```text
最终权限 =
    用户授权范围
    ∩ 项目权限
    ∩ 账号出站策略
    ∩ 父任务权限
    ∩ 当前任务权限
    ∩ Provider 可执行能力
    ∩ 当前租约范围
```

任何一个条件不满足，都不能将高风险任务交给该实例。

---

## 6.6 持久化审批

源码：

```text
C/orchestrationV2.ts:1639-1661
O/Orchestrator.ts:13930-14039
O/RuntimeRequestService.ts:78-116
```

一个运行时审批请求至少包含：

```text
requestId
nodeId
providerTurnId
nativeRequestRef
kind
status
responseCapability
decision
```

响应能力分为：

| 类型 | 含义 |
|---|---|
| `live` | 绑定仍然运行的 ProviderSession |
| `message` | 可通过后续消息回答 |
| `not_resumable` | 原生回调已丢失或无法继续 |

T3 还会专门校验 `acceptAlways` 的项目级授权能力。

值得借鉴的是：审批对象需要绑定到具体请求和执行实例，重启后不能把上一轮审批结果随意套用到新 Agent。

---

# 七、长上下文、接力、检查点与长期记忆

## 7.1 Provider 切换的五种策略

源码：

```text
O/ProviderSessionTransitionPolicy.ts:9-85
O/ProviderSwitchService.ts:61-117
```

核心函数：

```typescript
decideProviderSessionTransition()
```

可能返回：

| 策略 | 用途 |
|---|---|
| `reuse` | 直接复用现有会话 |
| `switch_model_in_session` | 原会话内切换模型 |
| `restart_and_resume` | 重建运行时，恢复原生会话 |
| `create_with_handoff` | 新建会话并注入可移植上下文 |
| `reject` | 无法安全完成切换 |

主要判断依据：

```text
driverKind
continuationKey
instanceId
runtimeMode
workspace
modelSelection
Provider 声明的切换能力
```

这里最值得忆桥学习的是 `continuationIdentity`。

同一款 CLI 的两个不同实例，不一定具备兼容的会话存储、账号身份和权限范围。

忆桥应该区分：

```text
原生续跑资格
跨平台接力资格
记忆读取资格
工作区写入资格
```

它们属于四个不同的授权判断。

---

## 7.2 跨 Provider 上下文接力

核心源码：

```text
O/ContextHandoffService.ts
O/ContextHandoffDelivery.ts
P/provider-core/src/server/handoffBudget.ts
```

### 接力内容生成

`ContextHandoffService.ts` 区分多种场景：

| 函数 | 行号 | 场景 |
|---|---|---|
| `prepareLegacyImport` | 516 | 导入旧历史 |
| `prepareForkDelta` | 578 | 提取 Fork 后的差异 |
| `prepareProviderHandoff` | 651 | Provider 更换 |
| `prepareSideChatContext` | 753 | 支线对话 |

策略包含：

```text
manual_context
fork_delta_summary
delta_since_target_last_seen
full_thread_summary
```

需要特别指出，`full_thread_summary` 的实际路径中包含 `renderHistory()` 对选取历史的格式化，不能仅凭名称理解成又调用了一个大模型自动生成摘要。

### 上下文预算

`P/provider-core/src/server/handoffBudget.ts:16-18`

```typescript
DEFAULT_HANDOFF_TOKEN_CAP = 16_000
```

`handoffBudget()` 位于 `:115-140`。

预算考虑：

- 当前模型上下文窗口。
- 已有原生上下文占用。
- 当前消息和附件。
- 后续执行预留空间。
- 最大接力字节数。

### 选择哪些信息进入接力包

`selectHistory()` 位于 `:286-357`。

实际选择优先级：

1. 最近一条有效用户指令。
2. 最近一条助手消息。
3. 最初的有效用户指令。
4. 最新活动结果。
5. 最近的文件变更。
6. 由近到远补充对话。
7. 剩余预算补充其他活动。

还会记录被省略的条目 ID，并明确历史内容属于上下文，不能自动成为新的高优先级指令。

**这比简单截取最后 N 条消息更适合忆桥的 `memory_relay`。**

---

## 7.3 接力投递也需要幂等

源码：

```text
O/ContextHandoffDelivery.ts:56-195
```

核心函数：

```typescript
deliverContextHandoffs()
```

主要机制：

```text
生成接力内容
    ↓
持久化 pending
    ↓
尝试原生历史注入
    ├── 成功 → injected
    └── 不支持 → 拼接到下一条消息
                     ↓
                   inline
```

若上一次已经标记 `pending`，但无法确定是否已注入同一个原生线程，代码会产生：

```typescript
ContextHandoffDeliveryUncertainError
```

避免盲目重复注入。

### 对忆桥的建议

未来 `memory_relay` 可以增加独立的交接包对象。

```json
{
  "handoff_id": "h_001",
  "task_id": "task_001",
  "source_attempt": "a_01",
  "target_attempt": "a_02",
  "base_commit": "abc123",
  "covered_event_seq": 156,
  "objective": "完成指定模块",
  "constraints": [],
  "verified_facts": [],
  "completed_actions": [],
  "pending_actions": [],
  "artifacts": [],
  "omitted_refs": [],
  "delivery_status": "pending"
}
```

补充一个 T3 无法直接替忆桥完成的步骤：接力包生成和交付前必须执行记忆作用域、账号身份及出站权限过滤。

---

## 7.4 长对话压缩与历史检索

### 空闲与后台压缩

源码：

```text
O/IdleCompaction.ts:51-93
O/IdleCompactionService.ts
O/BackgroundCompactionService.ts:205-342
```

实际机制包括：

- 检查 Provider 的压缩能力。
- 结合上下文使用量和缓存时间窗口。
- 排除直接重复压缩。
- 避免干扰仍有后台工作的会话。
- 部分适配器支持预先生成压缩结果。

### 历史搜索

源码：

```text
O/messageSearchIndex.ts:37-59,348-349,424-469
O/ThreadSearch.ts:91-93,212-225
```

实现包含：

- SQLite FTS5。
- Trigram 搜索。
- 面向中文、日文等短词的字符对索引。
- 索引不可用时的扫描回退。
- 排除部分归档、删除、委派及辅助线程。

中文双字词索引是值得 MemoBridge 对话档案库单独借鉴的工程技巧。

不过，这些能力主要解决历史内容定位和检索，未发现统一的跨项目语义事实治理系统。

---

## 7.5 Checkpoint 与 Diff

核心源码：

```text
S/checkpointing/CheckpointStore.ts
S/checkpointing/CheckpointDiffQuery.ts
O/CheckpointService.ts
O/CheckpointCaptureService.ts
O/CheckpointRollbackService.ts
S/vcs/GitVcsDriver.ts
```

### 工作原理

```text
执行前
    → 捕获 baseline

Agent 执行
    → 写入文件

执行结束
    → 捕获 completion checkpoint

对比两个 checkpoint
    → 生成 Diff
    → 支持回滚与成果审查
```

Git 后端的重要操作：

| 操作 | 源码位置 |
|---|---|
| 临时 Git Index | `S/vcs/GitVcsDriver.ts:1848` |
| `read-tree` | `:1967,2092-2093` |
| `write-tree` | `:2587,2736` |
| `commit-tree` | `:2745,2785` |
| `update-ref` | `:1301` |
| 恢复文件与暂存状态 | `:3476-3478,3517` |
| Diff | `:3746` |
| 提取相关路径 | `:3825` |

检查点引用前缀：

```text
S/vcs/VcsDriver.ts:15

refs/t3/orchestration-v2/checkpoints
```

通过临时 Index 和专用 Git 引用，可以创建工作区快照，避免直接将快照写入用户正常分支历史。

### 检查点并非始终存在

`O/CheckpointService.ts:44-45` 明确处理基线捕获过慢时继续启动的情况。

因此即便是成熟实现，也必须应对：

- 快照失败。
- 工作区过大。
- 非 Git 目录。
- 多仓库和子模块。
- 快照缺失。
- 执行已结束但快照仍未完成。

### 回滚保护

`O/CheckpointRestoreSafety.ts:17-47`

核心函数：

```typescript
isCheckpointRestoreIsolated()
```

会判断：

- 工作区是否独立。
- 是否存在其他活跃线程。
- 是否有仍可能写入的子 Agent。
- 工作目录是否与其他工作区重叠。

`O/CheckpointRollbackService.ts:389-444,533-540` 在实际恢复前再次检查隔离状态。

共享工作区不满足要求时，可以选择只回退对话。

**MemoBridge 应继承这一原则。不能因为 Agent 失败就自动将共享工作区恢复到旧快照。**

---

## 7.6 T3 是否已经具备长期记忆能力

| 能力 | T3 Code 源码表现 | 忆桥现有或应承担的职责 |
|---|---|---|
| 对话持久化 | 完整 | 统一归档多个平台 |
| 对话搜索 | FTS5、Trigram、CJK 索引 | 继续维护跨平台检索 |
| 上下文压缩 | 支持 | 引入任务和证据优先级 |
| 跨模型历史接力 | 支持 | 结合项目授权和账号隔离 |
| 跨线程 Fork 和总结回传 | 支持 | 升级为可审计任务交接 |
| Provider 原生记忆 | 部分支持 | 统一管理不同来源 |
| 跨项目长期语义事实库 | 未发现统一实现 | 核心职责 |
| 全局与项目约束红线 | 有运行策略及项目配置 | 持久化、可继承、可纠正的约束 |
| 事实来源与证据链 | 部分任务和 Git 证据 | 统一事实验证 |
| 记忆版本冲突与纠错 | 未发现等价的统一机制 | `supersede` 等版本治理 |
| 外部助手提案审批 | 运行时工具审批与结构化输出 | 保留 `--propose-only` 闭环 |
| 后台记忆管家 | 未发现等价的统一机制 | 继续使用 L2/L3 |

一个容易误判的文件：

```text
O/Adapters/claudeAutoMemoryRollback.ts:60-107
```

它通过 Claude 的 Write/Edit 记录处理原生自动记忆回滚，属于特定 Provider 的原生记忆维护。

另一个值得借鉴的模块：

```text
O/runOutput.ts:105-155
S/mcp/toolkits/thread/handlers.ts:390
```

T3 支持通过 `outputSchema` 和 `t3_submit_output` 验证结构化成果。

但结构合法无法证明结论真实、测试已经执行或提案值得进入长期记忆。

**这恰好是忆桥应继续强化的差异化能力。**

---

# 八、Git Worktree 并行隔离、回收与合并

## 8.1 工作区策略

源码：

```text
O/ThreadLaunchService.ts:93,717-822,1086-1133
S/mcp/toolkits/project/tools.ts:219-224
```

主要策略：

| 策略 | 含义 |
|---|---|
| `root` | 使用项目原始工作区 |
| `worktree` | 根据基础引用创建独立工作树 |
| `existing_worktree` | 使用已存在的工作树 |

外部调用还可以创建独立 Scratch 工作目录。

### 委派任务的隔离

`S/mcp/OrchestratorMcpService.ts:3628-3686`

当请求：

```json
{
  "isolation": "worktree"
}
```

系统会：

1. 获取父线程所在 checkout。
2. 解析父线程当前 `HEAD`。
3. 验证基础提交能够在项目仓库中找到。
4. 如果父分支仍指向对应提交，可以使用分支。
5. 否则使用确定的 commit SHA。
6. 将工作区准备作为延后启动任务。

未显式请求独立工作树时，子任务可能继续使用父线程的工作环境。

因此真正需要隔离的并行写任务应明确指定工作树策略。

---

## 8.2 Worktree 创建机制

核心文件：

```text
S/vcs/GitVcsDriverCore.ts:10874-11215
```

核心函数：

```typescript
createWorktree()
```

### 第一步：验证来源

- 拒绝可能被 Git 解释为参数的引用名。
- 检查工作目录与仓库根目录关系。
- 判断子目录是否真正由 Git 跟踪。
- 检查目标工作树目录配置。

### 第二步：生成稳定路径

源码 `:10923-10931`。

简化后的算法：

```text
identity = gitCommonDir + "\0" + targetBranch
hash = SHA256(identity)

path =
    worktreesRoot
    / repositoryName
    / branchPrefix + "-" + hash前16位
```

分支前缀限制为 23 个 UTF-8 字节，降低 Windows 长路径风险。

如果同名目录已经存在，再追加数字后缀。

### 第三步：按仓库与分支加锁

```text
GitVcsDriverCore.ts:2126-2130
GitVcsDriverCore.ts:10994-11011
```

关键函数：

```typescript
withSharedConfigLock()
withWorktreeCreationLock()
createBranchAt()
```

工作树创建锁采用 Git 公共目录和目标分支组成的键。

创建分支与 checkout 分开执行，缩短共享 Git 配置锁的持有时间。

### 第四步：执行 Git 操作

`GitVcsDriverCore.ts:11053-11065`

主体操作是：

```text
git worktree add ...
```

根据 Git 能力和场景附加：

```text
--no-checkout
--lock
--reason
```

还会处理：

- sparse checkout。
- 提前准备的工作树。
- checkout 缓存。
- 子模块更新。
- 创建取消。
- Git hook 失败。
- 清理和解锁。

V2 首版不需要复刻提前创建、checkout 缓存和复杂性能优化。

---

## 8.3 工作树复用

相关入口：

```text
S/git/GitManager.ts:4537-4649
O/ThreadLaunchService.ts:822,1086-1133
S/mcp/toolkits/project/handlers.ts:123-145,468-476
```

`projectWorktreePath()` 会使用已注册的工作树列表校验外部传入的目标路径。

`reuseExistingWorktree()` 用于特定已有工作区和分支处理流程。

忆桥复用工作树时应验证：

```text
仓库身份一致
目标路径真实存在
Git 注册关系合法
当前分支符合预期
没有其他写租约
工作树基线仍满足要求
```

不能仅凭目录名称相同就复用。

---

## 8.4 未提交改动如何处理

这里必须区分三种操作。

| 操作 | 未提交改动 |
|---|---|
| 创建普通 Worktree | 从 Git ref 创建，默认不复制原工作区未提交改动 |
| 执行 Checkpoint | 可以记录工作区内容，便于对比和回滚 |
| 跨机器 Thread Handoff | 有独立 Git bundle 和快照迁移机制 |

普通工作树行为明确记录在：

```text
S/mcp/toolkits/project/tools.ts:219-224
```

### 跨机器迁移是另一套机制

核心源码：

```text
S/peer/handoff/HandoffGit.ts
S/peer/handoff/ThreadHandoff.ts
S/peer/handoff/HandoffImport.ts
```

`HandoffGit.ts:21-57` 的 `HandoffPackage` 包含：

- 尚未推送的提交。
- 当前工作树快照提交。
- 未跟踪文件。
- 基础远程提交。
- 额外 checkout 信息。

后续实现还处理单独的暂存状态引用。

```text
HandoffGit.ts:1961-2068,2351-2371
```

当前单包大小上限：

```typescript
MAX_HANDOFF_BUNDLE_BYTES = 50 * 1024 * 1024
```

`ThreadHandoff.ts:667-668,1042-1049` 采用先打包、发送、导入，再将来源标为 `departed` 的流程。

### 对忆桥建议

首版优先支持同机接班和共享仓库独立 Worktree。

跨机器连未提交状态一起迁移，建议后置。它涉及文件来源、远程基线、子模块、暂存区、文件大小及传输权限，复杂度明显高于普通上下文接力。

---

## 8.5 工作树清理与风险

源码：

```text
S/vcs/worktreeRemoval.ts
S/storageCleanup.ts
S/vcs/GitVcsDriverCore.ts:11824-11941
```

重点机制：

- `linkedAdminDir()` 验证工作树 Git 管理目录。
- `removeLinkedWorktree()` 校验工作树注册关系。
- 拒绝误删被锁定的工作树。
- 使用 `t3-removing` 标记支持中途失败恢复。
- 处理软链接和实际目录身份。
- 检查目录内未提交变更。

`S/storageCleanup.ts:1169-1205` 使用：

```text
git status --porcelain=v1 -z
```

并根据保留规则决定是否检查未跟踪文件。

`C/settings.ts:1289-1300,1493-1501` 提供：

```text
any-local-files
uncommitted-changes
tracked-changes
```

默认保留规则是 `uncommitted-changes`，合并后删除和删除线程时清理工作树默认关闭。

**V2 第一阶段应更保守。**

只有可证明由忆桥创建、没有未提交和未确认的本地成果、没有存活 Agent 或写入租约的工作树，才进入可回收集合。

---

## 8.6 分支冲突与合并

### 一个容易造成架构误解的概念

```text
thread.merge_back
```

源码：

```text
O/Orchestrator.ts:7787-7826
O/ContextHandoffService.ts:578-637
```

它创建的是：

```typescript
OrchestrationV2ContextTransfer
```

包含：

```text
sourceThreadId
targetThreadId
sourcePoint
basePoint
resolution
```

用于将分叉后的对话上下文带回目标线程。

**该命令没有完成 Git 代码合并。**

T3 的实际代码合并还会通过平台 PR 服务或 Git 工作流程实现：

```text
S/pullRequest/PullRequestService.ts:2805-2823,2896-2909
P/source-control-github/src/server/GitHubPullRequestApi.ts
```

PR 合并前会校验宿主支持的策略，并在相应路径传递 `expectedHeadSha`。

本次未发现统一的多 Agent 成果自动裁决与语义冲突解决引擎。

### 忆桥应自行实现成果整合协议

```text
独立 Agent A → branch A → 成果包 A
独立 Agent B → branch B → 成果包 B
                          ↓
             独立对照与证据验证
                          ↓
                选择 / 拆分 / 拒绝
                          ↓
               唯一获授权的整合者
                          ↓
              检查基线、合并、验证
```

两份修改即使 Git 能干净合并，也可能存在业务语义冲突，因此不能用 Git 的合并成功替代成果验收。

---

## 8.7 端口与锁隔离

### 端口

T3 自己的开发运行器支持：

```text
T3CODE_PORT_OFFSET
T3CODE_DEV_INSTANCE
```

源码：

```text
scripts/dev-runner.ts:231-255,579-587,775-805
```

另有：

```text
S/preview/PortScanner.ts:50-75,101-119,372-377
```

通过监听端口、PID 与 `T3CODE_THREAD_ID` 等信息识别线程相关服务。

但这不等于每个由 Agent 启动的任意项目服务都自动获得独占端口。

### 工作区锁

`S/workspace/workspaceLease.ts` 的设计非常值得单独参考。

| 行号 | 机制 |
|---|---|
| 17–50 | 解析真实路径与最近存在的父目录 |
| 65–72 | Windows 路径大小写归一化 |
| 75–97 | 按路径创建带引用计数的信号量 |
| 99–114 | 工作区共享和独占锁 |
| 117–133 | 多目录先去重排序再依次加锁 |
| 136–181 | 区分启动、Git 修改、终端等操作 |
| 184–204 | 防止恢复操作与父子目录启动重叠 |

这些锁主要存在当前服务进程的内存中。

V2 应额外实现持久化写租约和独立的端口资源登记。

---

# 九、三条技术路线决策矩阵

## 9.1 路线①：直接复用或嵌入 T3 Code

```text
T3 Code
    ├── 多 Provider 执行
    ├── 多线程协作
    ├── 调度
    ├── 工作树
    └── MemoBridge MCP
            └── 记忆与档案
```

### 优势

- 快速获得成熟多 Provider 编码环境。
- 直接享受已有桌面、Web、移动、远程连接能力。
- 已有大量 CLI 兼容处理。
- 已具备代理委派、限流、审批、检查点等功能。

### 主要代价

1. 引入 Node、TypeScript、Effect、Electron 和前端工程体系。
2. 与现有 WinForms/WebView2 壳职责重叠。
3. T3 线程身份成为主要执行上下文。
4. 个人记忆、跨平台路由和任务所有权容易被拆散。
5. 需要长期维护上游 API、Schema 和数据库迁移兼容。
6. 多个核心 Provider 包是私有 workspace 包，并非独立稳定的公共 SDK。

最后一点可直接从以下文件确认：

```text
P/provider-core/package.json:2-3
P/provider-acp/package.json:2-3
```

### 许可注意

仓库 `LICENSE:1-12` 为 MIT。

`TRADEMARK.md:3-18` 明确将源码许可与名称、商标、图标、品牌资产区分。若实际分发修改后的项目，需要保留许可声明并处理独立品牌及第三方依赖许可。

**决策：不作为 MemoBridge V2 产品底座。**

---

## 9.2 路线②：在 MemoBridge 内轻量演进

```text
MemoBridge
    ├── Memory Core
    ├── Collaboration Core
    ├── Provider Adapters
    ├── Workspace Lease
    ├── Routing
    ├── Evidence & Proposals
    └── Desktop Pet
```

### 优势

- 现有投资全部保留。
- 延续 Python 标准库与 SQLite。
- 权限、账号隔离和长期记忆统一。
- 可以覆盖 WorkBuddy、DSH、网页和未来平台。
- 适合任意入口临时成为主控。
- 桌宠可以直接消费权威状态。

### 主要代价

- 必须自行承担 Windows 进程管理。
- 必须自行维护原生 Provider 差异。
- ACP、写租约、崩溃恢复需要真实集成验证。
- 初期 UI 和复杂编码环境不具备 T3 的完整能力。

**决策：作为 V2 的主路线。**

---

## 9.3 路线③：T3 与 MemoBridge 双系统松耦合

```text
MemoBridge
    ├── 长期记忆与档案
    ├── 协作任务所有权
    ├── 路由与授权
    ├── 成果审核
    └── T3 Connector
           │
           └── T3 Code
                ├── 多线程编码
                ├── Provider 管理
                ├── Worktree
                └── 原生会话与审批
```

### 优势

- 无需复制 T3 完整实现。
- 避免直接维护上游内部数据库。
- 可在用户已有 T3 时发挥成熟编码环境的价值。
- 后续仍可独立替换执行后端。

### 必须解决的问题

1. 外部 MCP 客户端的实际工具权限。
2. 双方任务 ID 映射。
3. 双方独立的任务状态和取消语义。
4. 成果读取与确认消费。
5. T3 启动的子任务是否遵守 MemoBridge 的写租约。
6. 额度数据能否通过授权接口获得。
7. 避免跨系统循环委派。

这里最关键的一条是：

**MemoBridge 和 T3 不能同时对同一个写任务进行独立重试、接班和分支合并。**

一个任务必须只有一个负责最终调度的控制方。

**决策：保留为可选 Connector，放在核心调度机制稳定之后。**

---

## 9.4 综合评分

以下为工程选型判断，采用 1–5 分，5 分最优。评分依据为本项目目标与维护成本，不属于实测性能指标。

| 评价维度 | 权重 | ① 直接嵌入 | ② 轻量自研 | ③ 松耦合集成 |
|---|---:|---:|---:|---:|
| 任意入口临时主控 | 20% | 2 | 5 | 4 |
| 现有技术栈复用 | 15% | 1 | 5 | 4 |
| 权限、记忆与账号隔离 | 15% | 3 | 5 | 4 |
| 成熟编码执行能力 | 15% | 5 | 3 | 5 |
| 动态路由与接班可控性 | 15% | 3 | 5 | 4 |
| 长期维护成本 | 10% | 2 | 4 | 3 |
| 初期可交付速度 | 10% | 4 | 3 | 4 |
| **加权总分** | **100%** | **2.80** | **4.40** | **4.05** |

结论：

> **②负责内核，③负责扩展。**

路线①只有在产品目标改成“以 T3 为主应用，忆桥作为其附属记忆服务”时才值得重新考虑。

---

# 十、MemoBridge V2 推荐架构

## 10.1 总体架构

```mermaid
flowchart TB
    subgraph Entry[协作入口]
        AG[Antigravity]
        CX[Codex]
        WB[WorkBuddy]
        DS[DSH]
        WEB[网页助手]
        UI[管理面板 / 桌宠]
    end

    Entry --> MCP[MCP / 本地控制接口]

    subgraph MB[MemoBridge Core]
        MCP --> AUTH[身份与权限]
        AUTH --> TASK[Task Coordinator]
        TASK --> ROUTE[Router]
        TASK --> LEASE[Workspace Lease]
        TASK --> EVENT[Event Store + Outbox]
        TASK --> HAND[Handoff]
        EVENT --> STATE[状态投影]
        EVENT --> WORKER[Execution Worker]
        HAND --> MEMORY[共享记忆 / 对话档案]
        TASK --> REVIEW[证据校验 / 提案审批]
    end

    WORKER --> ADAPTER[Provider Adapter Registry]

    ADAPTER --> CLI[原生 CLI / App Server]
    ADAPTER --> ACP[ACP]
    ADAPTER --> T3[T3 Connector]
    ADAPTER --> MANUAL[网页接力]

    STATE --> UI
    REVIEW --> MEMORY

    EVENT --> DB[(SQLite WAL)]
    MEMORY --> DB
    LEASE --> DB
```

### 最核心的架构原则

**入口可以变化，任务身份保持稳定。**

```text
今天由 Antigravity 发起
明天由 Codex 接班
之后由 WorkBuddy 验收
最终由用户确认
```

整个过程始终属于同一个 MemoBridge Task。

---

## 10.2 将临时主控与系统控制权分开

建议定义四种角色。

| 角色 | 职责 |
|---|---|
| Requester | 发起任务的用户或 Agent |
| Coordinator | 当前任务的临时协调者 |
| Executor | 实际执行子任务的 Agent |
| Reviewer | 独立复核成果的 Agent 或用户 |

另设固定的 MemoBridge 内核，负责执行所有不可委托的系统规则。

### 角色关系

```text
MemoBridge Core
    ├── 授权判断
    ├── 账号隔离
    ├── 租约发放
    ├── 任务状态
    ├── 预算上限
    └── 结果审计

临时 Coordinator
    ├── 拆分任务
    ├── 选择或建议执行者
    ├── 请求委派
    ├── 收集结果
    └── 提交整合建议
```

例如：

```text
用户从 Codex 发起
    ↓
Codex 成为任务协调者
    ↓
DSH 独立分析
WorkBuddy 只读审阅
Antigravity 执行写入
    ↓
Codex 汇总
    ↓
MemoBridge 校验和记录
```

未来即使 Coordinator 崩溃，MemoBridge 也能根据持久化任务图和交接包选择新的协调者。

---

## 10.3 最小数据模型

不建议完整复制 T3 的 Thread、Run、Attempt、Node、ProviderThread、ProviderTurn 多层数据模型。

V2 首版建议增加以下核心实体，具体表名以忆桥现有 Schema 规范为准。

| 表 | 主要字段 | 用途 |
|---|---|---|
| `collab_tasks` | `task_id, parent_id, project_id, coordinator_id, generation, status` | 逻辑任务及父子关系 |
| `collab_attempts` | `attempt_id, task_id, provider_instance_id, native_session_id, status` | 每次执行与接班 |
| `collab_events` | `seq, task_id, attempt_id, event_type, payload, created_at` | 可追溯事件 |
| `collab_receipts` | `command_id, request_hash, result_seq, status` | 命令幂等 |
| `collab_outbox` | `effect_id, kind, status, worker_id, retry_at` | 持久化待执行动作 |
| `workspace_leases` | `resource_id, task_id, attempt_id, epoch, expires_at` | 独占写入 |
| `provider_instances` | `instance_id, driver, credential_scope, capabilities` | 具体执行实例 |
| `provider_health` | `instance_id, quota_pool, remaining, reset_at, observed_at` | 动态状态 |
| `collab_artifacts` | `artifact_id, task_id, attempt_id, hash, evidence_ref` | 成果与证据 |
| `collab_handoffs` | `handoff_id, source, target, covered_seq, delivery_status` | 交接投递 |

现有的记忆库、档案库、提案盒应继续复用。

其中 `provider_health` 可先采用内存缓存加必要的持久化冷却记录，减少写放大。审批也可先复用既有提案对象的通用字段，但须明确区分运行时等待与长期记忆审批。

---

## 10.4 建议的状态机

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> routing
    routing --> waiting_resource
    routing --> ready

    waiting_resource --> ready
    ready --> running

    running --> waiting_approval
    waiting_approval --> running

    running --> waiting_children
    waiting_children --> running

    running --> reviewing
    reviewing --> completed
    reviewing --> routing

    running --> recovering
    recovering --> routing
    recovering --> uncertain

    uncertain --> reviewing
    uncertain --> failed

    running --> cancelled
    running --> failed

    completed --> [*]
    cancelled --> [*]
    failed --> [*]
```

建议将任务状态、执行实例状态和成果验收状态分开。

例如：

```text
Task        reviewing
Attempt     succeeded
Artifact    unverified
Lease       released
```

这样模型输出完成后，任务仍可以等待独立验证。

---

## 10.5 Provider Adapter 最小接口

建议首版只标准化下列能力。

```python
class ProviderAdapter(Protocol):
    async def probe(self) -> ProviderSnapshot:
        ...

    async def start(
        self,
        request: ExecutionRequest,
    ) -> ExecutionHandle:
        ...

    def events(
        self,
        handle: ExecutionHandle,
    ) -> AsyncIterator[ProviderEvent]:
        ...

    async def cancel(
        self,
        handle: ExecutionHandle,
    ) -> CancelResult:
        ...

    async def reconcile(
        self,
        handle: ExecutionHandle,
    ) -> ExecutionState:
        ...
```

根据实际 Provider 能力逐步增加：

```python
resume()
steer()
respond_to_approval()
read_usage()
inject_history()
```

### 静态能力标签

```json
{
  "driver": "codex",
  "transport": "app_server",
  "capabilities": {
    "structured_events": true,
    "native_resume": true,
    "steer": true,
    "approval_callback": true,
    "usage_probe": true,
    "workspace_sandbox": true,
    "independent_review": true
  }
}
```

上例属于建议的数据结构。实际值必须通过对应版本、实例配置和冒烟测试确认。

尤其要区分：

```text
平台理论支持
当前版本支持
当前账号允许
当前工作区允许
当前运行时可用
```

---

## 10.6 写租约是 V2 最重要的自研模块

### 写入原则

```text
同一受保护工作区
    → 同一时刻最多一个授权写入者

只读任务
    → 可以并行

不同独立 Worktree
    → 可以并行写入

主工作区成果整合
    → 串行
```

### 租约结构

```json
{
  "resource_id": "workspace_01",
  "owner_task_id": "task_01",
  "owner_attempt_id": "attempt_03",
  "epoch": 17,
  "mode": "write",
  "expires_at": "2026-12-26T15:30:00+08:00",
  "status": "active"
}
```

### 获取流程

```text
1. 识别工作区真实身份
2. 检查已有租约和重叠范围
3. BEGIN IMMEDIATE
4. 原子占用资源
5. 分配递增 epoch
6. 提交事务
7. 启动 Agent
8. 执行期间续租
9. 验证进程停止和成果状态
10. 释放租约
```

### 最大隐患：过期锁无法自动阻止旧进程继续写文件

假设：

```text
Agent A 获得租约 epoch=17
    ↓
MemoBridge 与 A 失联
    ↓
租约过期
    ↓
Agent B 获得 epoch=18
    ↓
Agent A 仍在操作文件
```

即使数据库内的租约状态完全正确，两个进程仍然可能同时修改工作区。

因此需要额外规则：

- 对经过 MemoBridge 的写操作检查 epoch。
- 对直连文件系统的 CLI，使用受控独立目录和进程树管理。
- 旧进程存活状态不明时，将工作区标为 `quarantined`。
- 进程回收未确认时，禁止新 Agent 直接接管同一工作目录。
- 必要时在新的独立 Worktree 中接班。
- 原工作区进入人工或自动对账流程。

**仅靠 SQLite 租约无法对不受控制的外部 CLI 实现文件系统级强制互斥。**

这是整个 V2 设计必须提前明确的技术边界。

---

## 10.7 动态路由算法建议

建议按四个阶段实现。

### 第一阶段：硬性过滤

```text
项目是否授权
账号出站规则是否允许
实例是否健康
所需能力是否具备
工作区权限能否强制执行
模型是否可用
额度是否已明确耗尽
是否属于被要求独立的评审组
```

任意硬条件不满足，直接排除候选实例。

### 第二阶段：额度共同体与冷却

参考 `DelegateLaunches.ts`。

以实际配额池为单位管理：

```text
quota_pool_id
credential_scope
model_family
remaining_ratio
reset_at
observed_at
cooldown_until
```

多个共享同一配额池的实例只能共享一份额度预算。

额度未知应单独标识，避免将未知值解释为剩余 100%。

### 第三阶段：软评分

可采用可解释的初始评分。

\[
Score_i =
0.35C_i+
0.20Q_i+
0.15R_i+
0.10H_i+
0.10P_i+
0.10L_i
\]

| 参数 | 含义 |
|---|---|
| \(C_i\) | 任务能力匹配度 |
| \(Q_i\) | 剩余额度与恢复时间 |
| \(R_i\) | 近期同类任务可靠性 |
| \(H_i\) | 当前上下文连续性 |
| \(P_i\) | 用户配置的偏好权重 |
| \(L_i\) | 当前资源可用程度 |

各指标归一化到 `[0,1]`。

这组权重只是建议的可测试初值，没有实测质量依据。首版可仅保留能力、额度、用户偏好和上下文连续性，待积累真实任务记录后再加入历史可靠性。

### 第四阶段：记录决策

路由决定应当能够输出：

```text
已选择：Codex Personal

原因
- 当前任务需要结构化工具事件
- 具备工作区写权限
- 保留原生会话
- 当前额度可用

排除
- DSH：本次任务要求的审批能力未验证
- WorkBuddy：当前实例忙碌
- 实验室 Pro：账号作用域不允许
```

决策记录可以复用于桌宠说明、调度调试和后续质量复盘。

---

## 10.8 降级、接班与独立对照

建议明确不同失败类型的处理。

| 失败类型 | 推荐处置 |
|---|---|
| 启动前不可用 | 重新选择实例 |
| 瞬时网络失败 | 在幂等和重试预算内恢复 |
| 额度耗尽 | 暂停等待或选择获授权的备用实例 |
| 模型能力不足 | 重新规划并交接 |
| 审批等待 | 保持等待，禁止通过换模型绕过 |
| 工作区冲突 | 停止写入，进入对账 |
| 原生执行结果未知 | 不自动重发有副作用的任务 |
| 进程无法确认停止 | 隔离原工作区 |
| 独立验收失败 | 指定整改任务，保留原证据 |

### 独立成果对照

建议支持三种协作模式。

| 模式 | 工作方式 |
|---|---|
| 委派执行 | 主控拆分任务，子 Agent 分工完成 |
| 独立审阅 | 审阅者只获得必要事实和目标，不接收前一位的判断 |
| 独立对照 | 两个执行者基于相同基线，在不同目录独立产生结果 |

独立对照的标准输入：

```text
相同用户目标
相同基础提交
相同硬约束
相同验收条件
独立执行上下文
独立输出
```

标准输出：

```text
结论
修改文件
证据引用
测试命令
实际结果
环境与参数
剩余风险
```

对照者在两份结果完成之后再获得双方成果。

如果任务需要真正的独立复核，应在路由阶段排除同一原生会话，并在用户有要求时排除同一模型或同一供应商。

---

## 10.9 桌宠应如何呈现真实协作状态

建议桌宠只订阅由内核生成的状态投影。

| 状态 | 可靠依据 | 桌宠表现 |
|---|---|---|
| 待命 | 无活动任务 | 普通待机 |
| 分派中 | 任务进入 `routing` | 查看任务列表 |
| 正在工作 | Provider 已确认执行 | 工作动作 |
| 多 Agent 协作 | 多个有效 Attempt | 显示参与者和数量 |
| 等待子任务 | `waiting_children` | 展示等待对象 |
| 等待用户 | 有待审批请求 | 温和提示 |
| 额度不足 | 有真实额度错误和重置时间 | 显示恢复时间 |
| 正在接班 | 交接包已生成，新实例准备中 | 交接动作 |
| 验收中 | 执行结束，证据未完成验证 | 检查成果 |
| 状态未知 | 失联或恢复未完成 | 明确显示待确认 |
| 已完成 | 验收通过 | 完成反馈 |

有两条重要限制。

1. 不依据模型输出中的“我已经完成”直接标记完成。
2. 不通过固定计时器模拟思考、进度百分比和剩余额度。

桌宠只消费已有事件，不直接调用模型判断其他模型在干什么。

---

# 十一、逐模块复用决策

| 模块 | 决策 | 理由 |
|---|---|---|
| 忆桥共享记忆库 | **直接复用** | 已有核心资产 |
| 对话档案库 | **直接复用** | 已覆盖跨平台历史 |
| `memory_relay` | **直接复用并扩展** | 增加结构化交接与确认 |
| `roundtable` | **直接复用并重构执行入口** | 将固定角色演进为运行时角色 |
| L2/L3 记忆管家 | **直接复用** | 保持长期记忆治理 |
| 外部助手提案盒 | **直接复用** | 继续隔离外部提案与正式记忆 |
| WinForms/WebView2 | **直接复用** | 当前桌面入口足够 |
| T3 对外 MCP 工具 | **可选直接调用** | 通过正式授权接口使用 |
| T3 EventSink | **借鉴思路** | Python + SQLite 重写 |
| T3 CQRS 投影 | **借鉴思路** | 保留必要的状态投影 |
| T3 Effect Outbox | **借鉴思路** | 实现待执行动作与恢复分类 |
| T3 Provider Adapter | **借鉴思路** | 精简为 Python Protocol |
| T3 ACP Runtime | **借鉴协议处理** | 利用平台原生协议能力 |
| T3 动态准入 | **重点借鉴** | 账号额度池、限速、公平性 |
| T3 Context Handoff | **重点借鉴** | 预算、覆盖范围和投递确认 |
| T3 Git Checkpoint | **分阶段借鉴** | 优先独立工作树与可验证 Diff |
| T3 Workspace Lease | **借鉴并加强** | 扩展到完整执行生命周期 |
| 任意入口临时主控 | **必须自研** | 统一跨平台任务所有权 |
| 持久化串行写租约 | **必须自研** | 现有 T3 启动租约覆盖不足 |
| 综合能力与额度路由 | **必须自研** | 适应忆桥特有授权和任务分类 |
| 跨平台独立对照 | **必须自研** | 成果隔离、证据裁决与验收 |
| Plus/Pro 数据隔离 | **必须自研并强制执行** | 高于普通 Provider 认证隔离 |
| 桌宠协作状态 | **必须自研** | 面向真实运行事件 |
| Effect-TS 全套栈 | **明确不引入** | 与现有 Python 运行时重复 |
| Electron 桌面壳 | **明确不引入** | 与当前桌面壳职责重叠 |
| 完整 T3 数据库 Schema | **明确不引入** | 耦合上游内部实现与迁移 |
| 全量永久事件重放 | **首版不引入** | 状态恢复与审计可以分层完成 |
| 自研复杂远程隧道 | **首版不引入** | 优先使用现有授权连接能力 |
| 全平台统一 PTY | **首版不引入** | 优先结构化协议，减少平台差异 |
| 分布式消息集群 | **明确不引入** | 当前任务规模缺乏引入依据 |

---

# 十二、V2 分阶段最小可行架构

以下为建议的技术落地顺序，不预设版本号和开发日期。

## 阶段一：统一协作任务内核

**目标：消除写死的主从关系。**

实现：

- `Task + Attempt`。
- 临时 Coordinator。
- 统一任务状态。
- 命令幂等回执。
- SQLite Outbox。
- 现有 Codex、WorkBuddy、DSH 执行入口适配。
- 最小状态订阅。

保持现有 CLI 执行方式，不同时更换全部底层协议。

验收标准：

- Codex 可以发起 WorkBuddy 任务。
- WorkBuddy 可以发起 Codex 任务。
- 不同入口可以读取同一任务状态。
- 相同命令号重复提交不会产生两个逻辑任务。
- 服务重启后可以找回未完成任务。

## 阶段二：写租约与进程治理

**目标：避免多 Agent 并发损坏用户工作区。**

实现：

- 工作区真实身份。
- 单写者租约与 epoch。
- Windows Job Object 或经过验证的进程树回收。
- 取消后的进程确认。
- 独立 Git Worktree。
- 失败工作区隔离。
- 基础成果 Diff。

验收标准：

- 两个入口同时请求同一工作区写入，只允许一个进入执行。
- 大小写和链接别名不能绕过写锁。
- 旧 Attempt 迟到的终态事件不能覆盖新 Attempt。
- 旧进程存活情况未知时禁止接管原目录。
- 工作树中存在未确认成果时不自动删除。

**这一阶段应先于自主写入和自动接班开放。**

## 阶段三：结构化 Provider 与 ACP

**目标：让系统可靠观察和控制 Agent。**

优先顺序建议：

| 次序 | 平台 | 原因 |
|---|---|---|
| 1 | Codex App Server | 原生事件、权限、额度、会话恢复 |
| 2 | Antigravity ACP | 与现有主从协作关系直接相关 |
| 3 | DSH ACP | 已有 CLI 基础，源码存在专门兼容参考 |
| 4 | WorkBuddy CLI | 保持现有工作流，按实际能力扩展 |
| 5 | 通用 ACP Registry | 扩展后续兼容平台 |
| 6 | T3 Connector | 可选编码执行后端 |

某个平台不具备可靠的只读限制时，只允许其进入明确授权的隔离环境，或者限制为提案型任务。

## 阶段四：动态路由、降级与自动接班

实现：

- 静态能力标签。
- Provider 健康与登录状态。
- 账号级额度池。
- 限流退避与恢复。
- 路由决策日志。
- 上下文交接包。
- 原生续跑和跨平台接班。
- 最大委派深度、重试次数、任务预算及循环检测。

验收标准：

- 模拟额度耗尽后，能够选择合法备用实例。
- 用户明确指定模型时不静默更换。
- 无合法执行者时保持等待或返回清晰原因。
- 自动接班不重复已经确认执行的外部动作。
- 不能通过降级或接班放宽权限。

## 阶段五：独立成果对照与桌宠

实现：

- 并行只读审阅。
- 同基线独立实现。
- 结构化成果提交。
- 证据验证。
- 受控整合。
- 桌宠实时状态。
- 异常恢复和待用户决策提示。

桌宠从第一阶段就可以使用基础状态。高级交互动效随内核成熟后逐步补充，避免 UI 先承诺尚未实现的协作能力。

---

# 十三、建议建立的关键验证用例

T3 当前已有一些值得直接参考的测试设计。

| 参考测试 | 验证内容 |
|---|---|
| `O/EffectOutbox.test.ts:167` | 领取期间已取消的动作不能启动 |
| `O/EffectOutbox.test.ts:212` | 同一动作只允许一个 Worker 领取 |
| `O/EffectOutbox.test.ts:356` | 取消后解除同线程后续任务阻塞 |
| `O/ThreadStream.test.ts:100-126` | 小范围重放与超限快照回退 |
| `O/CheckpointRestoreSafety.test.ts:511-525` | 工作树恢复及多仓库隔离 |
| `O/CheckpointService.test.ts:470` | 保留原有未提交工作基线 |
| `P/shared/src/usageLimits.test.ts:55` | 新线程模型回退 |
| `P/shared/src/usageLimits.test.ts:148-157` | 超额许可与未知重置时间 |
| `O/Adapters/AcpRegistryAdapter.test.ts:2433` | ACP 配额失败时保留重置时间 |

以上为源码中确认存在的测试用例，本轮没有执行这些测试。

MemoBridge V2 建议至少覆盖以下故障场景。

| 编号 | 故障注入 | 必须满足的结果 |
|---|---|---|
| T01 | 同一命令提交两次 | 只有一个逻辑任务 |
| T02 | 提交事务后、启动 CLI 前崩溃 | 任务可恢复 |
| T03 | CLI 已启动但确认消息丢失 | 先对账，不盲目重发 |
| T04 | 两个入口同时请求写入 | 串行执行 |
| T05 | 工作区路径包含中文、空格和 junction | 锁身份一致 |
| T06 | Agent 忽略取消并留下子进程 | 不提前释放写入资格 |
| T07 | 额度异常返回 429 | 排队、冷却或合法降级 |
| T08 | 多实例共享同一账号 | 不重复计算配额 |
| T09 | 子任务申请更高权限 | 拒绝 |
| T10 | 旧 Agent 在接班后恢复连接 | 旧 epoch 不再拥有当前任务控制权 |
| T11 | 网页助手提交未经验证的结果 | 只进入提案或待验收状态 |
| T12 | 跨个人 Plus 与实验室 Pro 接力 | 阻断未授权内容出站 |
| T13 | 子任务递归委派父任务 | 检测并终止循环 |
| T14 | 工作树存在用户新增未跟踪文件 | 阻止自动删除 |
| T15 | 模型声称测试通过但没有执行证据 | 保持未验证状态 |

---

# 十四、最终工程决策

建议正式确认以下九项架构决策。

| 编号 | 决策 |
|---|---|
| ADR-01 | MemoBridge 继续采用 Python 3.12、SQLite WAL、MCP 和现有轻量桌面壳 |
| ADR-02 | MemoBridge 是任务、权限、租约、证据和长期记忆的权威管理者 |
| ADR-03 | 任意授权入口均可发起任务并成为临时 Coordinator |
| ADR-04 | 使用 Task、Attempt、Event、Receipt、Outbox 构建最小持久化协作模型 |
| ADR-05 | MCP 负责能力调用，ACP 与原生结构化协议负责 Agent 执行 |
| ADR-06 | 同一工作区执行期独占写入，不同 Worktree 可以授权并行 |
| ADR-07 | 路由先执行授权和能力过滤，再考虑额度、可靠性与用户权重 |
| ADR-08 | Agent 生成的成果必须经过证据校验，外部记忆修改继续采用提案审批 |
| ADR-09 | T3 Code 作为可选外部编码执行环境，避免直接依赖内部数据库和 Effect 运行时 |

---

## 最终结论

T3 Code 最有价值的部分集中在四项工程能力：

1. **如何把一次 Agent 请求变成可追踪、可恢复的持久化执行任务。**
2. **如何统一差异明显的 CLI、SDK 和 ACP，同时保留各平台的原生能力。**
3. **如何实现真实 Agent 委派、额度感知和执行准入。**
4. **如何安全处理会话续跑、上下文交接和工作区生命周期。**

忆桥应当直接吸收这些经验，同时将产品重心放在 T3 尚未完整覆盖的领域。

> **T3 Code 擅长管理编码 Agent 的执行环境。**
>
> **MemoBridge V2 应专注于管理跨平台 Agent 之间的任务关系、授权边界、长期知识和可信成果。**

两套系统存在相当多的能力重合，但没有必要让忆桥重新实现整套 T3 Code。

**最终推荐路线为②主导、③可选。第一优先级是任务内核与执行期写租约，第二优先级是结构化 Provider 和动态路由，最后再全面开放自主接班与并行成果对照。**
