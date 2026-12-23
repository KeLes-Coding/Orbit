# Orbit Runtime Protocol v1

**状态：设计草案，尚未实现。** 面向 Orbit 后端、执行器、客户端和业务扩展开发者。下文的“必须”是实现约束，“建议”是可替换的策略。协议版本 `1` 与文档评审轮次、模型版本及 LangGraph 版本无关。

评审顺序：[附录 A：当前行为](#legacy-runtime) → [附录 B：切换决策与验收](#runtime-gap) → 第 1–6 章目标契约。D1–D6 已确定；Orbit 尚未上线，前后端一次性切换，不提供旧协议适配层。

用户应当能在刷新页面后回答：**这次请求由谁处理，执行到了哪一步，哪些操作已经发生，下一步需要谁做什么？** 服务重启后，执行器还必须知道哪些操作不能再做一次。

v1 统一执行身份、命令、状态、事件、查询和恢复语义。LangGraph 负责图、循环、并行、子图、中断与检查点；Orbit 负责授权、执行记录、公共事件和结果。普通聊天是只有模型步骤的特例。GitHub Trending 是验收场景，不是协议类型。语音、具体工具集、长期记忆检索策略和调度器选型不在本版范围内。

## 1. 身份与边界

**一张消息树，一棵执行树，一条 Turn 事件序列。** 消息树表达用户选择的对话路径；执行树表达委派及调用关系；序列只表示提交顺序，不表示并行任务之间的依赖。

| 实体 | 身份与约束 |
|---|---|
| Turn | 一次被接受的逻辑请求。恰有一个根 Run。`trigger` 为 `chat / api / schedule`；`conversation_id` 可空。创建时固定所有者、输入、上下文来源和执行预算。 |
| Run | 一个 Agent 实例。记录 `agent_id`、不可变的 `agent_revision`、`turn_id`。根的 `parent_run_id` 和 `parent_step_id` 均为空；子 Run 必须指向同 Turn 父 Run 的一个 `delegate` Step，不得成环。 |
| Step | 一个逻辑操作，归属一个 Run。`kind = model / tool / delegate`。以 `step_id` 标识，不以节点名、工具名或数组下标标识。一个 `delegate` 只创建一个子 Run；并行委派创建多个 Step。 |
| Attempt | 一个 Step 的第 `attempt` 次实际尝试，从 1 连续递增。相同 Step 最多一个未结束的 Attempt。失败重试不覆盖旧结果。 |
| Message | 对话可见内容，仍由消息树管理。输入可被多个 Turn 引用；每条新输出只属于一个 Turn，关联生产它的 Run。内部工具结果不自动成为可见消息。 |
| Artifact | 持久化产物，归属 Turn 和生产 Run；以 `artifact_id + revision` 引用不可变版本，不把大文件塞进事件。 |
| Stream | 订阅，不是执行实体。一个 Turn 可以没有订阅者或有多个订阅者。断开连接不取消任务。 |

Orbit 实体 ID、命令 ID、事件 ID 使用 UUID 字符串。模型的 `tool_call_id`、LangGraph 的 `thread_id / checkpoint_ns / checkpoint_id` 和供应商请求 ID 是外部不透明字符串，不能替代 Orbit ID。时间为 UTC RFC 3339，顺序以 `seq` 而非时钟为准。

### 1.1 四个容易混淆的动作

| 动作 | 身份与行为 |
|---|---|
| 重连 `subscribe` | 读取同一 Turn 的事件，不启动图、不调用模型。 |
| 恢复 `resume` | 继续同一 Turn、Run 和已记录的逻辑操作；只允许从已验证的恢复点继续。 |
| 自动重试 | 同一 Step，新增 Attempt，累加实际费用；不得重新委派已存在的子 Run。 |
| 重新生成、编辑、用户主动重跑 | 新 Turn、新根 Run，固定输入路径；编辑和重新生成记录 `source_message_id`，能确定来源 Turn 时才关联 `source_turn_id`。主动重跑必须有来源 Turn。均不改写旧执行。 |

### 1.2 Loop 与工具关联

每个 Run 独立计数 `iteration`，从 1 开始。每次新的模型决策开启一轮；其触发的工具与委派继承该轮号，并以 `caused_by_step_id` 指向模型 Step。模型重试不增加轮号。非模型触发的确定性步骤可没有轮号。循环回到同一节点是新 Step，恢复同一逻辑调用则复用原 Step。

模型适配层必须保留完整的 assistant 工具请求，包括同轮多个调用的 ID、名称及参数。流式参数先按调用位置组装，结束后校验，禁止执行半截 JSON。`(model_step_id, tool_call_id)` 唯一定位一个逻辑工具或委派步骤。缺失或重复的调用 ID 视为模型协议错误，不用消息 ID 猜测。下一轮按请求顺序为每个调用回填一个匹配 ID 的结果或明确错误，不把重试暴露成多个工具结果。

模型、工具与子 Run 的内部输入输出按访问策略保存；只向用户公开允许展示的内容和执行摘要。协议不要求记录模型私有推理。

## 2. 生命周期与控制权

Turn 与根 Run 共享生命周期；对外 Turn 状态是根 Run 状态的投影，必须在同一事务内更新。子 Run 有独立状态。`waiting` 是业务等待，`interrupted` 是执行中断，不能混用。

```mermaid
stateDiagram-v2
    [*] --> pending
    pending --> running
    pending --> cancelled
    pending --> failed

    running --> waiting
    waiting --> running
    running --> interrupted
    interrupted --> running

    running --> cancelling
    waiting --> cancelling
    interrupted --> cancelling
    cancelling --> cancelled

    running --> completed
    running --> failed
    waiting --> failed
    interrupted --> failed

    completed --> [*]
    failed --> [*]
    cancelled --> [*]
```

| 当前 Run 状态 | 允许的下一状态 | 条件 |
|---|---|---|
| `pending` | `running / cancelled / failed` | 已接受，尚未执行；启动失败需给出原因。 |
| `running` | `waiting / interrupted / cancelling / completed / failed` | 全部可执行路径均等待输入时才进入 `waiting`。 |
| `waiting` | `running / cancelling / failed` | 等待项已解决且存在可运行路径时继续；超时按固定策略处理。 |
| `interrupted` | `running / cancelling / failed` | 接管者核对检查点、未决副作用及执行版本后才能恢复。 |
| `cancelling` | `cancelled` | 停止派发，撤销等待项，收敛子树并记录在途操作的最终或未知结果。 |
| `completed / failed / cancelled` | 无 | 终态不可重开。 |

Step 状态为 `pending / running / waiting / retrying / completed / failed / cancelled`。`pending` 可以直接取消或因参数、权限校验失败而失败；可在执行前进入 `waiting`。`running` 可等待子任务、结束或转为 `retrying`；等待解除后回到 `pending`（尚未执行）或 `running`（已有尝试）。`retrying` 只能开始下一尝试、失败或取消。任何非终态均可取消。Attempt 从 `running` 进入 `completed / failed / cancelled / unknown`；`unknown` 表示无法确认外部操作结果，不表示操作没有发生。

**聚合规则：**

- 父 Run 在所需子任务未结束时不得完成。其他分支仍可执行时父级保持 `running`，同时列出所有未决等待项。只有等待中的子任务时，等待原因向上传播。执行器失联且无法继续时向根传播 `interrupted`。
- 委派在创建时固定失败策略：默认 `required`，失败或取消阻断父任务成功并收敛其余分支；`best_effort` 允许父任务携带结构化警告继续。工具失败是否交回模型修正由工具策略决定。失败的 Step 不必然等于失败的 Run。
- 取消向下传播，不等于回滚。取消与完成竞争时，以锁定执行记录后先提交的合法转换为准。进入 `cancelling` 后拒绝新步骤；迟到结果只能用于核对，不能令执行重新成功。终态前必须关闭所有非终态后代、等待项与输出消息。
- 超时、模型轮数、工具调用次数、委派深度、并发数和 Token 上限在创建时固定。子 Run 共用根预算，派发前原子预留，完成后按实际用量结算。未知用量标为未知，不记为零；汇总只统计叶级模型尝试，避免重复累计。耗尽后停止新调用并明确报告 `budget_exceeded`。

## 3. 命令协议

按部署现有 API 前缀挂载 `POST /runtime/v1/commands`。身份由服务端认证上下文确定，不接收客户端声明的所有者、权限或检查点地址。命令统一包含 `version: 1`、`command_id`、`type`、`data`；非创建命令另含 `turn_id`、`expected_revision`。`revision` 是控制状态版本，创建时为 1，生命周期和等待项变化时递增，正文增量不改变它。

| `type` | `data` 必填内容 | 约束 |
|---|---|---|
| `turn.create` | `agent_id, trigger, input` | `trigger=chat` 按 §3.1 校验；其他输入按 Agent 声明的 Schema 校验。 |
| `turn.cancel` | `reason` | 取消根和全部后代。 |
| `run.cancel` | `run_id, reason` | 限本 Turn 子树，适用委派失败策略。 |
| `turn.resume` | `resume_point_id` | 仅 `interrupted`；使用服务端签发并校验的恢复点，不能绕过审批。 |
| `approval.respond` | `request_id, decision` | `approve / reject`；绑定等待项、执行者权限、工具版本与参数摘要；参数变更必须重新审批。 |
| `turn.retry` | `source_turn_id` | 信封 `turn_id` 必须等于来源，来源须为终态；返回新的 Turn。不得自动复用旧审批或重复不确定的写操作。 |

```json
{
  "version": 1,
  "command_id": "00000000-0000-4000-8000-000000000001",
  "type": "turn.create",
  "data": {
    "agent_id": "research",
    "trigger": "api",
    "input": {"question": "找出值得研究的开源项目，并列出来源。"}
  }
}
```

成功返回 `202 {command_id, turn_id, root_run_id, conversation_id, revision, accepted_at}`，无会话时 `conversation_id=null`。仅表示命令和待执行工作已可靠保存。相同主体下相同 `command_id` 与相同规范化请求重放返回首次回执；不同请求复用 ID 返回 `409 idempotency_conflict`。先鉴权，再查重，最后校验版本。新 ID 请求过期版本、重复审批或非法转换返回 `409`，不得再次调度。

错误体统一为 `{code, message, retryable, request_id, details?}`。未认证 `401`，不可见资源 `404`，已知资源但操作权限不足 `403`，无效参数 `422`，限流 `429`。`409 revision_conflict` 提供当前 `revision`；调用者刷新后自行决定是否提交新命令。HTTP 成功不等于执行成功，执行失败由状态与事件表达。

### 3.1 聊天创建：固定输入，不追随最新叶节点

`data.input` 以 `operation` 区分四种请求。每次新的用户操作生成新 `command_id`；网络重发必须复用原 ID 和原请求。下表未列出的分支定位字段不得混用。

| `operation` | 定位字段 | 业务输入与效果 |
|---|---|---|
| `new` | 不传会话或消息 ID | 新问题；可带 `chat_mode, metadata`。原子创建会话和首轮。 |
| `send` | `conversation_id, parent_message_id, expected_path_revision` | 新问题；父节点必须显式指定，只有确实从根开始时传 `null`。 |
| `edit` | `conversation_id, source_message_id, expected_path_revision` | 新问题；来源必须是用户消息。在原父节点下创建同级用户版本，不覆盖原分支。 |
| `regenerate` | `conversation_id, source_message_id, expected_path_revision` | 来源必须是助手消息；沿用其父用户问题与附件，不接收替换正文或附件，生成同级助手版本。 |

新问题要求 `content` 去空白后非空或 `file_ids` 非空。四种操作均可选 `llm_config_id, model`，服务端校验并固定实际模型。校验消息、附件和会话的归属与可访问性；路径变化不能把无效锚点降级为当前叶节点。

受理事务一次写入命令去重记录、必要的会话及消息、附件绑定、Turn、根 Run、初始事件、待派发工作与回执。失败整体回滚；外部调用只能在提交后派发。并发重复提交必须返回同一组 ID，不能先创建两份会话再去重。

`path_revision` 是会话路径选择版本，由会话读取及切换响应返回，每次改变选中路径时递增。它不同于 Turn 的 `revision` 和事件的 `seq`。受理时按指定节点创建分支，仅当路径版本匹配才更新选中指针；版本过期仍创建原节点下的分支，但不改写当前选择或其 `active_child` 链。后续输出也不能抢占用户已切换的路径。

### 3.2 停止与完成竞争

停止针对明确的 `turn_id` 或 `run_id`，不猜测会话里最后启动的任务。回执丢失时重发原创建命令取回 ID，再查快照。提交取消后客户端显示“正在停止”；`202`、断网或本地中止均不是 `cancelled`。完成先提交则保留完成结果；取消先提交则按 §2 收敛。版本冲突时刷新快照，终态直接展示，不以本地状态覆盖。

## 4. 事件协议

**一条 Turn 只有一个游标空间。** 根、并行子 Run、工具和消息共享从 1 开始的连续 `seq`。事件不可变，`event_id` 全局唯一，`(turn_id, seq)` 唯一。按 Turn 串行分配提交序号；回滚不得留下可见空洞。`seq` 和版本号为 JSON 安全正整数，读取起点允许 `after=0`。

```json
{
  "version": 1,
  "event_id": "00000000-0000-4000-8000-000000000002",
  "type": "attempt.started",
  "occurred_at": "2026-12-19T10:30:00.000Z",
  "turn_id": "00000000-0000-4000-8000-000000000003",
  "seq": 18,
  "run_id": "00000000-0000-4000-8000-000000000004",
  "step_id": "00000000-0000-4000-8000-000000000005",
  "data": {"attempt": 2}
}
```

上例除 `run_id / step_id` 外均必填。Turn 级事件省略两者；Run 级必须有 `run_id`；Step、Attempt 级必须同时有两者。消息及产物附生产 Run。父子关系由 `run.created` 与快照给出，不在每个事件重复。`data` 必须按 `type` 做判别校验。

### 4.1 核心事件目录

同一事实只发布一种权威事件。工具和子 Agent 不另建与 Step、Run 重复的生命周期。下表列出必填字段，`?` 为可选；`null` 仅用于明确无父级或无会话。

| `type` | `data` | 语义 |
|---|---|---|
| `turn.created` | `root_run_id, conversation_id, trigger, revision` | 首条事件，初始为 `pending`。 |
| `run.created` | `agent_id, agent_revision, parent_run_id, parent_step_id, failure_policy?` | 初始为 `pending`；子 Run 必填委派策略。 |
| `run.status_changed` | `from, to, revision, reason?, error?` | 根的转换同步决定 Turn 状态。失败必有 `error`。 |
| `step.created` | `kind, name, iteration?, caused_by_step_id?, tool_call_id?, input_summary?` | 初始为 `pending`；模型发起的调用必须有来源与调用 ID。 |
| `step.status_changed` | `from, to, error?, output_summary?` | 失败必有 `error`。 |
| `attempt.started` | `attempt` | 对应一次实际执行。 |
| `attempt.finished` | `attempt, status, duration_ms, usage?, error?, result_ref?` | `status` 必为 Attempt 终态；失败或未知必有 `error`。 |
| `step.progress` | `summary, current?, total?` | 可合并的进度，不改变生命周期。 |
| `approval.requested` | `request_id, action_summary, arguments_digest, expires_at, revision` | 归属 Step，生成一次性等待项。 |
| `approval.resolved` | `request_id, decision, revision` | 用户决策或系统 `expired / cancelled`。 |
| `message.created` | `message_id, role` | 创建可见输出。 |
| `message.delta` | `message_id, channel, delta` | `channel = content / reasoning_summary`；只追加允许展示的文本。 |
| `message.finalized` | `message_id, status, content_ref` | 引用已保存的最终或部分内容，替换临时拼接结果。 |
| `artifact.published` | `artifact_id, revision, media_type, title` | 可查询的不可变版本。 |
| `turn.closed` | `status, revision, usage, warnings` | 最后一条事件，状态与根终态一致；用于封闭序列，不是第二次状态转换。 |

`error` 至少包含 `code, message, retryable`，可带安全的 `details`；`usage` 为 `{input_tokens, output_tokens, complete}`，计数为非负整数或未知 `null`。`warnings` 为错误摘要数组。所有 `*_ref` 只能通过受权查询解析，不是访问凭证。

### 4.2 一致性与传输

1. 每次业务转换在同一数据库事务中更新执行记录、写入对应事件和必要的待派发工作。根终态与 `turn.closed` 同事务提交。通知只在提交后发送；通知丢失可通过持久日志补读。
2. v1 的有序事件全部可回放。高频文本先合并再分配 `seq`，同事务更新可恢复的文本快照。心跳用 SSE 注释，不占序号。未持久化的供应商 token 不是公共事件。
3. SSE `id` 为十进制 `seq`，`event` 为 `type`，`data` 为完整 JSON 信封。单连接只订阅一个 Turn。传输至少一次；客户端按 `(turn_id, seq)` 去重，发现缺口停止追加并补读，不以时间戳重排。
4. 订阅者只能收到同一可见序列。敏感内容在入公共日志前脱敏；不得按权限静默跳过某些序号。内部诊断、密钥、原始检查点与私有工具载荷不进入该序列。
5. 同一主版本只允许新增可选字段或不改变状态语义的通知。客户端可跳过未知通知并推进游标；未知生命周期转换、缺少必填字段或不支持的主版本须明确报错，不能伪装成成功。改变状态语义、字段含义或删除字段必须升主版本。

## 5. 查询、重连与历史

以下均为 `GET /runtime/v1` 下的资源。查询、订阅、恢复及产物读取都必须校验主体与资源归属。

| 路径 | 返回 |
|---|---|
| `/turns?conversation_id={id}&active=true` | 本会话全部非终态 Turn 摘要：`turn_id, root_run_id, input_message_id, output_message_ids, status, revision, through_seq, pending_approval_count`。尚无输出时返回空列表。 |
| `/turns/{id}` | 一致快照：`turn_id, root_run_id, status, revision, through_seq, runs, steps, pending_approvals, messages, artifacts, usage`。包含各分支已提交的可见文本。 |
| `/turns/{id}/events?after=N&limit=L` | 按 `seq` 升序返回 `{items, next_after, has_more}`。只返回 `seq > N`；空页游标不变。 |
| `/turns/{id}/stream?after=N` | SSE 补读后转实时；已结束且追平时关闭。 |
| `/runs/{id}` | 身份、父级、状态、预算、用量、起止时间、等待原因、允许的动作。 |
| `/steps/{id}` | 逻辑输入输出摘要、来源、调用关联、每次 Attempt 的耗时、错误与受权结果引用。 |

刷新或切换分支时，先取可见路径和全会话任务摘要。仅自动订阅输出节点位于当前路径的 Turn；尚无输出时以当前叶节点对应的输入定位，有歧义时仅列摘要供选择。其他分支只显示状态和待审批数，不将其正文写入当前路径。摘要游标不能代替正文快照游标。

客户端先读快照，再从 `through_seq` 订阅。快照与游标必须来自同一一致性视图；服务端补读与实时切换不能漏掉窗口内的提交，可先注册通知再循环按游标读取数据库。重连时 `Last-Event-ID` 优先于初始 `after`。负数或非法游标返回 `422`，超过当前末尾返回 `409 cursor_ahead`。保留期外的游标返回 `410 cursor_expired`，客户端重新取快照，不得悄悄从最新位置续接。

未关闭 Turn 的日志不裁剪；自 `turn.closed` 提交起保留 7 天。日志过期不删除最终快照、命令回执或去重记录，后者随任务保留。相同命令在第 8 天重发仍返回原回执，不再派发。可回放指恢复公开执行过程，不承诺逐 token 重现供应商输出。用户删除任务时同步处理日志、回执、快照、检查点和产物的归属引用。

## 6. LangGraph 执行与持久化

```mermaid
flowchart LR
    E[LangGraph 执行] --> A[Checkpoint]
    E --> B[Execution Records]
    E --> C[Event Log]
    A --> A1[恢复执行]
    B --> B1[查询与管理]
    C --> C1[观察与回放]
```

| 事实 | 权威来源 | 不承担的职责 |
|---|---|---|
| 可见对话与分支选择 | Orbit `Message` 树 | 不从消息状态猜测整个 Run 的结果。 |
| 执行管理与审计 | Orbit Turn、Run、Step、Attempt、等待项、事件日志 | 不靠 SSE 连接存活来判断任务是否运行。 |
| 图内状态、待执行节点、恢复位置 | LangGraph 持久化 Checkpointer | 不把内部状态直接当产品 API 或审计日志。 |
| 长期偏好、外部业务事实 | 有作用域的 Store 或业务数据库 | 不在恢复过程中把历史工具输出无条件写回长期记忆。 |

### 6.1 数据库逻辑模型

```mermaid
erDiagram
    CONVERSATION |o--o{ TURN : contains
    CONVERSATION ||--o{ MESSAGE : contains
    TURN |o--o{ MESSAGE : produces
    TURN ||--|{ RUN : executes
    TURN ||--|{ EVENT : emits
    RUN |o--o{ RUN : delegates
    RUN ||--o{ STEP : contains
    STEP ||--o{ STEP_ATTEMPT : attempts
    STEP ||--o{ APPROVAL : requests
    RUN ||--o{ ARTIFACT : produces
    RUN ||--o{ CHECKPOINT_REF : references
```

图中只画主要归属关系。后台 Turn 可以没有会话；一个 Turn 恰有一个根 Run，其余均为子 Run。`produces` 只表示输出归属，输入消息可以被多个 Turn 引用。

| 实体 | 关键字段 | 约束 |
|---|---|---|
| `TURN` | `id, conversation_id, input_message_id, source_turn_id, trigger, revision` | 状态投影自根 Run；重跑保留来源。 |
| `COMMAND_RECEIPT` | `principal_id, command_id, request_digest, turn_id, response, accepted_at` | `(principal_id, command_id)` 唯一；保存首次回执，不从最新快照重建。 |
| `CONVERSATION` | `id, active_leaf_message_id, path_revision` | 路径版本与选中指针原子更新。 |
| `MESSAGE` | `id, conversation_id, parent_message_id, turn_id, run_id, status` | 新输出关联同一 Turn 的生产 Run；输入和旧消息无需虚构生产者。 |
| `RUN` | `id, turn_id, parent_run_id, parent_step_id, agent_id, agent_revision, status` | 每个 Turn 仅一个无父级的 Run；非空 `parent_step_id` 唯一。 |
| `STEP` | `id, run_id, kind, iteration, caused_by_step_id, tool_call_id, status` | 模型发起的调用按 `(caused_by_step_id, tool_call_id)` 唯一。 |
| `STEP_ATTEMPT` | `step_id, attempt, status, started_at, finished_at, result_ref, error, usage` | `(step_id, attempt)` 唯一；同一步最多一个未结束的尝试。 |
| `APPROVAL` | `request_id, step_id, arguments_digest, expires_at, decision` | 每个请求只能决策一次。 |
| `EVENT` | `event_id, turn_id, seq, run_id, step_id, type, data, occurred_at` | `event_id` 全局唯一，`(turn_id, seq)` 唯一。 |
| `ARTIFACT` | `artifact_id, revision, turn_id, run_id, media_type, storage_ref` | `(artifact_id, revision)` 唯一，已发布版本不可变。 |
| `CHECKPOINT_REF` | `run_id, thread_id, checkpoint_ns, checkpoint_id` | 保存完整恢复引用，不复制 LangGraph 内部状态。 |

### 6.2 分支隔离

v1 默认**每个根 Run 独立执行线程**。接受请求时固定输入消息路径、上下文版本、Agent/工具定义版本和父结果引用。从选定路径构建新图的初始状态，不从会话的“最新 checkpoint”隐式续写。跨 Turn 只继承明确声明的上下文，不复制未决调用、审批和临时节点。现有 `Conversation.thread_id` 作为旧会话关联保留，不直接作为并发执行的唯一恢复键。

同一 Run 恢复使用原执行线程。保存完整 `(thread_id, checkpoint_ns, checkpoint_id)` 与 Orbit Run 的映射；子图可共享线程但使用不同命名空间，不能靠解析命名空间推断业务父子关系。仅显式 Agent 委派创建子 Run，普通子图不自动等于 SubAgent。切换可见分支不取消后台执行，较晚完成的旧分支不得抢占当前可见叶节点。Fork 复制允许继承的可见上下文，不共享可变图状态。

Fork 在同一一致性视图中检查从根到目标节点的复制范围。若包含 `streaming` 消息，返回 `409 fork_path_unsealed`，不创建新会话。目标之后的开放输出不影响从更早的已封存节点 Fork；原执行继续。

### 6.3 崩溃窗口与副作用

LangGraph 检查点和 Orbit 事务不假设原子提交。执行器需持有可过期租约与单调递增的接管代次，过期执行器不能再提交状态。图节点按可重放的逻辑调用键关联 Step；不得使用每次重放都重新生成的随机 ID 作为唯一关联。

| 恢复时观察到的事实 | 必须采取的动作 |
|---|---|
| 已写入派发意图，尚未领取 | 接管并派发，复用原逻辑 Step。 |
| 已保存工具结果，图尚未推进 | 返回已保存结果，不再次执行工具。 |
| 图已有已完成节点，Orbit 缺少对应完成记录 | 按稳定调用键核对已保存结果并幂等补记；无法证明时标记 `interrupted`，不推定成功。 |
| 工具已发出请求，外部结果未知 | 记录 `unknown`。只读操作可按预算重试；写操作先按幂等键查询或核对，无法确认则阻止自动重放。 |
| 模型输出中途断开，供应商不可续传 | 将旧输出明确封为 `partial`，新尝试使用新输出 ID；禁止把两次生成拼成一条完整回答。 |

工具声明必须包括名称、版本、输入输出 Schema、权限、超时、重试与副作用等级 `read_only / idempotent_write / non_idempotent_write`。写操作的幂等键按逻辑操作固定，不能随 Attempt 改变。审批应置于副作用之前；恢复时重新鉴权。没有外部系统协作时，不承诺副作用恰好一次。执行器恢复依赖已保存版本，不兼容时停止并报告 `incompatible_revision`。

## 7. 贯穿示例：研究任务

用户请求：“分析今天值得关注的开源项目。”主 Agent 选出两个项目，分别委派 A、B。以下是 A 正在重试、B 等待授权时的执行视图，耗时与用量为示意值。

```text
Main Agent · 运行中                              [停止执行]
│
├─ ✓ 获取 Trending                                   0.8s
├─ ✓ 筛选候选项目                                    1.2s
│
├─ Research Agent A · 运行中
│  ├─ ✓ 获取 README                                  0.3s
│  └─ ↻ 读取核心源码
│     ├─ 第 1 次 · 超时                              5.0s
│     └─ 第 2 次 · 执行中
│
└─ Research Agent B · 等待授权
   ├─ ✓ 获取 README                                  0.4s
   └─ ◇ 读取受限资料                           [批准] [拒绝]

2 个子 Agent · 1 次重试 · 1 项待授权 · 16.2k Tokens
```

这里的两次读取是同一 Step 的两个 Attempt。B 等待授权时，A 仍能继续；A 完成后，主 Agent 才进入 `waiting`。下表是**省略普通转换后的语义轨迹**，不是逐帧 SSE。

| 阶段 | 执行记录 | 用户可见结果 |
|---|---|---|
| 接受请求 | Turn T、根 R、模型步骤 M1；第 1 轮产生两个委派 D1、D2 | 一个任务，两个并行分支。 |
| A 读取超时 | D1 → 子 Run A → 工具 S；Attempt 1 失败，S 进入 `retrying` | 展开 S 可见错误与次数，A 未失败。 |
| B 请求授权 | D2 → 子 Run B → 工具 Q；Q 与 B 等待，生成请求 P | 根仍在运行，因为 A 可继续。 |
| A 成功 | S 的 Attempt 2 成功，A 完成，D1 完成 | 根转为 `waiting`，只有 P 阻塞。 |
| 浏览器刷新 | 快照到 `through_seq=48`，订阅 `after=48` | 不重复读取，不再次请求授权。 |
| 批准 P | 校验 `expected_revision`；记录一次决策，恢复 B，执行 Q | 重发相同命令只返回首次回执。 |
| 汇总 | B 及 D2 完成，根第 2 轮 M2 使用两份结果，发布报告、封存回答 | 根完成，最后一条为 `turn.closed`。 |

验收还必须覆盖：普通聊天无委派；同轮多个工具返回顺序相反；子树取消与迟到结果；重复事件与游标过期；工具写入后进程崩溃；分支 A、B 并发完成后从 A 继续；跨用户读取遭拒。每个场景必须同时核对最终快照、事件顺序、调用次数与实际副作用，而不是只检查最后一条消息。

## 8. 现有 Orbit 的迁移边界

旧版聊天从助手消息 ID 派生 `stream_id`，在进程内保存和重放事件。P1.6.3 已移除这些 HTTP 入口和前端旧流客户端，历史消息不转换成 v1 执行记录。

1. **先冻结契约。** [Pydantic 协议包](../backend/app/protocol/)定义命令、事件、快照与错误，导出 JSON Schema。由此生成 TypeScript 类型并构建运行时校验器，生成物不手改；以共享正反例及 CI 差异检查防止协议漂移。
2. **一次切换最小聊天图。** 停止接受旧生成请求并等待在途任务收尾，再同步切换前后端。首个场景为一个根 Run、一次模型 Step，无工具。移除旧生成、取消、流查询和订阅入口，不双写、不投影旧事件。`has_active_run` 仅聚合非终态根 Run。
3. **再接入工具和委派。** 先跑通一个只读工具和完整模型回填，再验证并行子图、重试及审批。历史消息保留内容与分支，不伪造执行历史。

**冻结 v1 前的实现验证：** §8.3 记录持久化原型的结果和限制。生产实现仍须保留公开身份、分支隔离和不重复执行的约束。

### 8.1 P0.2 协议包使用边界

在 `backend/` 下执行 `python -m app.protocol.schema`，标准输出为一份 Draft 2020-12 JSON Schema，根 `oneOf` 的 `title` 区分命令、回执、事件、分页、错误与各查询结果。执行 `python -m pytest tests/protocol` 运行独立用例。导出文件不手工维护。

- 使用 `TypeAdapter(Command)` 和 `TypeAdapter(Event)` 解析判别联合。输出用 `model_dump_json(exclude_unset=True)` 保留显式空值并省略未设置项；`from` 是线上字段，Python 属性名为 `previous`。未知事件的版本与通知分流属于后续传输层。
- Schema 描述载荷形状；跨字段、调用关联、执行树和状态转换还需 Pydantic 校验及 [lifecycle](../backend/app/protocol/lifecycle.py) 守卫。事件只能检查静态转换边，不能证明调用者有权转换。执行器必须从受控记录构建 `RunFacts`，不得接受客户端提交的守卫事实。
- 这里不负责鉴权、Agent 专属输入校验、事务锁、去重落库、超时调度或检查点恢复。§3–5 的 HTTP 与 SSE 行为仍是目标设计，尚未接管聊天。

### 8.2 P0.3 前端契约

激活后端 Python 环境（与 CI 一致使用 Python 3.11、Pydantic 2.14.4，或通过 `PYTHON` 指定解释器绝对路径）。在 `frontend/` 安装锁定依赖后执行：

```sh
npm run protocol:generate
npm run protocol:check
npm run protocol:test
npm run typecheck
```

模型变更时一并提交 `src/protocol/schema.json` 和 `src/protocol/types.ts`。`protocol:check` 只比较生成结果，不写文件。前后端共用 [wire.json](../backend/tests/protocol/wire.json)：每个根契约提供一个合法值，反例覆盖顶层字段（数组整体替换）。

从 `@/protocol` 导入 `isProtocol`，对已解析的 JSON 按预期根类型进行校验。例如 `isProtocol("Event", value)` 成功后，TypeScript 可按 `value.type` 缩小事件类型。校验不填默认值、不转换类型；仅覆盖 Schema 表达的结构和格式，不代替 §8.1 的业务守卫，也不自动接管旧 SSE。

参考：[LangGraph 持久化](https://docs.langchain.com/oss/python/langgraph/persistence) · [中断](https://docs.langchain.com/oss/python/langgraph/interrupts) · [子图](https://docs.langchain.com/oss/python/langgraph/use-subgraphs) · [工具调用](https://docs.langchain.com/oss/python/langchain/models)

### 8.3 P0.4 持久化原型

[原型](../backend/prototypes/langgraph_runtime.py)单独使用 Python 3.11+、LangGraph 1.3.5 和 SQLite Checkpointer 3.2.0，不改变主应用的 Python 下限。激活环境后在 `backend/` 执行：

```sh
python -m pip install -e '.[prototype]'
python -m pytest -qs prototypes/langgraph_runtime.py
```

| 实验 | 观察与约束 |
|---|---|
| 同一前缀并发执行 A、B，重开数据库后从 A 继续 | 第三个线程只带入 A 的显式路径，原线程不变。单模型节点额外输入 64 KiB ASCII 时，`checkpoints.checkpoint` 与 `writes.value` 合计多约 256 KiB。此数不含索引、WAL 和元数据，不是固定倍率。长历史应评估不可变路径引用或受控上下文窗口。 |
| 两个并行子图均中断 | 同线程、不同命名空间。重建图后按 `Command(resume={interrupt_id: decision})` 先拒绝右侧，再批准左侧。左侧等待 ID 保持不变，右侧未再次处理。业务层须另存审批请求到中断 ID 的映射。 |
| 并行子图共享输入 | 默认输出会把共同的 `task` 写回两次，引发 `InvalidUpdateError`。本例用 `output_schema` 限制各自输出；确需共写时须定义合并规则。 |
| 派发意图已提交，尚未执行 | 重启复用同一逻辑键，完成一次写入。 |
| 外部已写，结果未提交 | 标为 `unknown`，连续两次恢复均被守卫阻止；不自动再次写入。 |
| 结果已提交，图尚未推进 | 节点重入时复用回执。图已完成但缺少完成记录时，按键和回执补记；若移除结果凭据，停止并标为 `interrupted`。 |

故障实验使用临时目录内三个独立数据库（图、模拟 Orbit 记录、模拟外部写入），子进程在指定边界直接退出。外部表不去重，以实际行数检测重复执行。仅验证单接管者、同步持久化和模拟写入；不证明生产数据库租约、并发接管、真实供应商幂等或端到端恰好一次。尚未接入聊天、审批 API 或生产存储。

### 8.4 P1.1 PostgreSQL 持久化基础

[迁移 20261219_0011](../backend/alembic/versions/20261219_0011_add_runtime_execution_records.py) 新增六张 `runtime_*` 表，不回填旧消息。`runtime_turns` 保存输入、预算、根引用、控制版本和事件高水位；状态取根 Run，不维护第二份状态。`runtime_runs`、`runtime_steps`、`runtime_step_attempts` 记录执行树、逻辑调用键和分次结果。`runtime_events` 只保存协议事件，`runtime_command_receipts` 独立保留首次响应。

[RuntimeRepository](../backend/app/repositories/runtime.py) 绑定已认证用户，调用方用 `async with session.begin()` 包围整个业务操作，异常必须退出事务回滚。按 PostgreSQL 默认 `READ COMMITTED` 隔离级别使用：

1. 鉴权后先调用 `lock_command`。命中直接返回原回执；未命中才检查控制版本、锁定路径或创建会话。`create_turn` 内部也会查重，但不能替代首发建会话前的锁。聊天输入须由上层先解析为同一会话中的消息。
2. 同一 Turn 的转换先锁 Turn 行，更新记录和 `through_seq` 并追加事件；根终态要求同时传入匹配的 `TurnResult`。`create_turn` 自动保存回执，其他控制命令由上层在同一事务内调用 `save_receipt`。仓储不提交、不调用外部工具。
3. `events` 返回授权范围内的一页；读事务应在推送网络数据前结束。`prune_events` 仅清理当前主体关闭满 7 天的事件，保留最终结果与回执；尚未接入定时调度。

本阶段不含 HTTP/SSE、路径版本切换、审批、消息与产物投影、派发队列、租约、预算扣减或检查点核对。`retry_allowed` 仅供执行器在核对副作用和策略后传入，不接受客户端直接指定。表结构就绪不表示已可对外返回 `202`。

在 `backend/` 使用独立测试库验证（`ORBIT_TEST_DATABASE_URL` 为 `postgresql+asyncpg://` 地址，未配置时集成测试跳过）：

```sh
ORBIT_DATABASE_URL="${ORBIT_TEST_DATABASE_URL:?}" python -m alembic upgrade head
python -m pytest tests/test_runtime_repository.py
```

### 8.5 P1.2.1 内部命令受理

[accept_turn](../backend/app/services/runtime.py) 使用独立事务。调用方从认证上下文提供主体，从服务端提供 Agent 版本、预算和必需的 `authorize` 授权检查。检查须只读，不提交事务；拒绝时抛出异常。授权成功后才查重，重放不重新选择模型或绑定附件。

支持 `api`、`schedule` 和聊天 `new`。首发锁定并绑定未过期的待绑定附件，创建会话和用户消息，实际配置和模型写入 Turn 输入，回执摘要仍基于原命令。`send`、`edit`、`regenerate` 尚不支持。当前只写到 `pending` 根 Run，不创建助手占位，不提供可靠派发或 HTTP `202`。运行 `python -m pytest tests/test_runtime_acceptance.py`；数据库用例沿用 §8.4 的隔离库要求。

### 8.6 P1.2.2 根任务首发 Outbox

迁移 `20261222_0012` 创建 `runtime_outbox`，并补入未关闭且根 Run 仍为 `pending` 的 Turn。升级时暂停旧写入方，迁移后再启动新代码。`create_turn` 在受理事务内写入首发记录，主键为 `turn_id`，不复制输入。回执重放不重新入队。

调用方在短事务内用 `RuntimeRepository.lock_next_dispatch()` 按用户、入队时间和 Turn ID 扫描，跳过其他事务已锁定的任务。无通知也可扫描；只读取不会出队。根 Run 经 `change_run` 从 `pending` 转为运行、取消或失败时，同一事务移除记录。回滚释放锁并恢复记录。不得持锁执行外部调用。

首发队列只覆盖启动前的恢复。提交 `running` 后崩溃的处理见 §8.7。未开放 HTTP `202`。

### 8.7 P1.2.3 可重放根任务 Worker

暂停旧写入方并执行 `alembic upgrade head`（`20261222_0013`）。Turn 新增租约持有者、过期时间和接管代次。旧 `running` 任务没有租约，不猜测其恢复点；降级前先停止 Worker 并排空任务，降级会删除租约。

[RuntimeWorker](../backend/app/services/runtime_worker.py) 由调用方显式构造，传入会话工厂、用户、`agent_id`、`agent_revision` 和异步 `execute(lease) -> Usage`。`run_once()` 尝试处理一个任务；`run(stop)` 循环扫描，设置 `asyncio.Event` 后不再领取新任务。未挂载到 FastAPI，也不自动消费现有聊天。

- 首次领取在同一事务内锁定 Turn、启动根 Run、移除 Outbox 并写入租约。执行期间不持数据库锁，默认租期 30 秒，每 10 秒用独立事务续期。时间以 PostgreSQL 为准。
- 仅注册可安全重放的无步骤执行器。过期接管要求用户、Agent 和版本匹配，根仍为 `running` 且无 Step。接管递增代次，不改变控制版本，不重复发布启动事件。已创建 Step、外部写入结果未知或依赖检查点的执行不得使用此重放路径。
- Worker 写入必须绑定领取时的 `WorkerLease`。锁定 Turn 后校验身份、代次与有效期。取消先提交会撤销租约，迟到结果被拒绝；`cancelling` 仍需控制方收敛。执行器异常封存为 `failed`，进程中断则等待租约过期。执行器可能被调用多次，不保证外部操作恰好一次。

### 8.8 P1.2.4 Worker 故障验收

`run(stop)` 遇到 SQLAlchemy 标记为失效的连接、连接错误或异步超时时，记录警告并等待一个轮询间隔，再按数据库状态扫描。不会直接重交旧结果。单次入口 `run_once()` 仍向调用方报告连接异常；未标记连接失效的数据库错误不会被轮询循环吞掉。

在 §8.4 的隔离 PostgreSQL 库迁移到 `head` 后，于 `backend/` 执行 `python -m pytest tests/test_runtime_repository.py -k 'competing or disconnect'`：

- 四个 Worker 竞争同一首发任务，仅一个执行器取得第一代租约。
- 独立子进程在领取提交后硬退出。四个 Worker 等待租约自然过期，仅一个以第二代接管，日志不重复启动或关闭。
- 模拟执行器返回前断开专用池的连接，首次结果写入失败。轮询恢复后执行器再次运行，最终只关闭一次。

以上用例使用可重放模拟执行器，不涉及真实模型、外部写入或数据库实例重启。一次关闭不代表执行器只被调用一次。

### 8.9 P1.3.1 最小聊天执行图

Python 3.11+ 在 `backend/` 安装 `python -m pip install -e '.[runtime]'`。LangGraph 为可选依赖，现有聊天不加载此模块。使用 §8.4 的隔离测试库，运行 `python -m pytest tests/test_runtime_acceptance.py -k chat_graph`；未安装 LangGraph 或未配置测试库会跳过。

[run_chat_graph](../backend/app/services/runtime_chat.py) 接收会话工厂、已认证用户 ID、首代 `WorkerLease` 和显式注入的 `client`，异步执行 `START -> model -> END`。仅支持 `chat` 模式的 `new` 首发。以根 Run ID 配置独立 `thread_id`，按 Turn 的输入消息 ID 读取路径，检查会话归属和固定模型是否仍可用。模型调用前释放事务，数据库对象和模型配置不放入图状态。

返回 `LLMCompletion`，助手消息按 §8.12 封存，图本身不提交根终态。P1.11 起，接管时若根 Run 已有步骤则拒绝重新调用并报告 `chat_recovery_required`；无步骤时见 §8.23。测试使用模拟客户端，不调用外部供应商。

### 8.10 P1.3.2 模型调用记录

首发图以根 Run 内固定的 `chat:model:1` 标识逻辑 Step。调用前在一个短事务中校验租约和输入、创建 Step 并启动 Attempt；提交后才调用模型。再次进入正在执行或已结束的 Step 时拒绝重复调用。调用后在新事务中重新核验租约，记录耗时、Attempt 结果与 Step 状态。用量支持 `input_tokens/output_tokens` 和 `prompt_tokens/completion_tokens`，缺失的数量保留为 `null`。

调用明确失败时记录 `failed`，识别到超时、连接中断或调用任务被取消时记录 `unknown`，两者均以失败 Step 结束且不自动重试。公共错误不含供应商异常原文。若进程崩溃、租约失效或结果事务未提交，已启动的 Attempt 可能仍为 `running`。§8.7 不自动接管已有 Step 的任务，不能根据完成事件重建回答。

### 8.11 P1.3.3 PostgreSQL 检查点

在 `backend/` 使用 Python 3.11+ 安装 `python -m pip install -e '.[runtime]'`。确认 `ORBIT_DATABASE_URL` 指向目标 PostgreSQL 后，部署时依次运行：

```sh
python -m alembic upgrade head
python -c 'import asyncio; from app.core.config import settings; from app.services.runtime_checkpoints import setup_checkpoints; asyncio.run(setup_checkpoints(settings.database_url))'
```

迁移 `20261222_0014` 只管理 `runtime_checkpoint_refs`。第二步需要建 schema 和表权限，由官方保存器在 `orbit_langgraph` 内执行自己的迁移，可重复运行，不在请求中建表。使用 [checkpoint_connection](../backend/app/services/runtime_checkpoints.py) 打开独立连接，显式传给 `run_chat_graph(..., checkpoint_connection=connection)` 启用同步检查点；不传则沿用无检查点模式。

图执行前校验租约并预留 Step，节点内启动 Attempt。每次保存器写入后，在独立的 Orbit 事务中重新校验租约，按 `(run_id, checkpoint_ns)` 更新 `thread_id` 和 `checkpoint_id`。根命名空间为空串。`load_chat_checkpoint` 按用户和 Turn 查引用，再读取精确 ID。两次写入不原子：如出现较新的未登记状态，不自动选取；数据缺失时报错，不自动调用模型。

图状态含 Turn ID 和回答正文，不是公开消息或事件。检查点库按敏感数据保护。删除 Run 会级联删除引用，但不会删除保存器数据；回退 `0014` 会丢失引用，保留独立 schema。保留策略和线程清理仍待接入，首发恢复见 §8.13。隔离库运行 `python -m pytest tests/test_runtime_acceptance.py -k checkpoint` 验证重连、用户隔离和精确读取。

### 8.12 P1.3.4 非流式助手消息封存

模型返回后，在租约保护下锁定 Turn、会话与原输入消息。回答始终挂在 `input_message_id` 下；仅当它仍是当前叶节点且没有选中子节点时，才更新父节点和会话的选中指针。此规则只用于 `new` 首发，不替代后续路径版本校验。

同一事务写入助手消息、`message.created`、`message.finalized`、`attempt.finished` 和 Step 终态。成功时保存正文、模型配置 ID、供应商、模型名及规范化用量；`result_ref` 与 `content_ref` 均为 `message:<UUID>`。失败或结果未知时封存空正文的 `failed` 消息，仅保留脱敏错误，不产生成功结果引用。消息与事件不写入私有推理或供应商原始元数据。非流式路径不发 `message.delta`。

封存失败时整个输出事务回滚，先前提交的 Attempt 可能仍为 `running`。封存成功后最终图检查点仍可能写入失败，不得据此重新调用模型。运行 `python -m pytest tests/test_runtime_acceptance.py -k chat_graph` 验证分支隔离、消息引用、失败与回滚。

### 8.13 P1.3.5 首发聊天恢复与故障验收

[recover_chat_graph](../backend/app/services/runtime_chat.py) 是独立的内部恢复入口，不由通用 Worker 自动调度。调用方须重新授权，提供已认证主体、Turn ID、服务端 Agent ID 和版本，以及 §8.11 的检查点连接。仅领取租约已过期、根仍为 `running` 且已有首发模型 Step 的普通聊天。领取时递增代次，活跃、已关闭、已中断或版本不匹配的任务返回 `None`。

1. 核对模型 Step、最新 Attempt、成功结果引用、同一根 Run 的封存事件、助手消息归属、父节点、模型及用量。未结束的 Attempt 结算为 `unknown`，不重放模型请求。
2. 按登记的完整引用读取原线程。若检查点仍停在模型节点，用 `aupdate_state(..., as_node="model")` 写入已保存的回答；若已结束且与回答一致，直接复用。恢复入口不接收模型客户端，不生成第二条消息。
3. 确认图已结束且正文一致后，使用原用量提交 `completed` 和一次 `turn.closed`。结果无法证明、引用缺失或正文冲突则进入 `interrupted`，不关闭 Turn。数据库故障继续抛出，待租约过期后可重新核对。

在隔离库执行 `python -m pytest tests/test_runtime_acceptance.py -k chat_graph`。故障用例覆盖消息已提交但最终检查点写入失败、最终检查点已存在、输出事务回滚和正文冲突。仅适用于单模型非流式首发，不负责工具副作用或 `interrupted` 后的人工恢复。

<a id="legacy-runtime"></a>

### 8.14 P1.4 内部快照与事件订阅

`RuntimeRepository.active_turns` 按主体和会话返回所有分支的活跃摘要，不返回正文。`snapshot` 在短事务内共享锁定 Turn，按同一水位读取执行树、尝试、用量和已封存的输出。写入方必须先锁定同一 Turn。当前尚无审批、产物和控制入口，对应集合与可执行动作为空。调用方应先结束快照事务，再用 `through_seq` 订阅。

迁移 `20261222_0015` 建立 `runtime_outputs`，新输出随消息封存事务记录 Run 归属。历史数据从同一会话的助手消息与 `message.finalized` 或模型步骤的 `message:` 引用回填。迁移前日志已清理且没有结果引用的旧失败消息无法可靠归属，不按分支位置猜测。回退会删除关联表，重新升级只能恢复仍有依据的关联。

`await open_event_stream(sessions, user_id, turn_id, after=..., last_event_id=...)` 在返回异步迭代器前校验主体归属和首个游标。每页在独立事务中读取事件与关闭标记，发送 SSE 帧及等待时不占连接。默认每页 100 条，空页间隔 1 秒轮询，空闲约 15 秒发送注释心跳；关闭且追平后结束。断开只停止读取。当前是内部事件流，不提供模型逐 token 输出；HTTP 路由、身份注入、错误码映射和前端重连尚未接入。

### 8.15 P1.5 普通聊天 HTTP 与独立 Worker

在现有 API 前缀下挂载 §5 的六个查询及 `POST /runtime/v1/commands`。只接收 `agent_id=chat`、`trigger=chat` 的普通聊天创建（`new/send/edit/regenerate`）和单根聊天 `turn.cancel`。不提供委派取消、审批、重试和手工恢复。订阅用现有认证头；分页默认 100，最大 500。非流式完成后重新读取消息，不能把 `content_ref` 当正文。

先升级数据库至 `20261222_0016`，安装 `runtime` 依赖并按 §8.11 初始化检查点。在 `backend/` 使用与 API 相同的数据库，单独启动 `python -m app.services.runtime_dispatch`。此进程会消费普通聊天任务并调用用户配置的模型，未启动时任务保持排队。每进程串行领取，模型图超时 120 秒；已有步骤的过期任务走精确恢复。取消撤销写入权限，在途调用按未知封存，不保证供应商停止计费。

会话及路径切换响应包含 `path_revision`。提交后仅在版本仍匹配时选中输出。旧路径请求不会覆盖当前分支。旧聊天端点暂保留，不能对同一消息同时使用两个执行入口。

### 8.16 P1.6.1 前端 Runtime 客户端

`frontend/src/api/runtime.ts` 提供命令、活跃摘要、快照和订阅。`watchTurn` 先取快照，按已确认序号订阅，重复事件忽略，缺口分页补读，断线有限退避，过期重新取快照。取消 `AbortSignal` 仅停止观察；停止任务须显式提交 `turn.cancel`。创建命令不自动重试，重发须复用原对象和命令 ID。

### 8.17 P1.6.2 普通聊天页切换

`useConversations` 使用 Runtime 命令首发、续发、编辑和重新生成，继续通过会话 API 读取选中路径、切换分支和 Fork。运行前须按 §8.15 部署 Worker。当前只在消息封存后显示完整回答，没有逐 token 输出，也不回退到旧聊天写接口。

`useRuntimeChat` 仅在聊天页观察当前路径。多个候选无法唯一匹配时不自动订阅或停止。重新生成时在当前标签页保存回执关联，刷新后须同时匹配用户、会话、路径版本、来源消息、父问题和服务端活跃任务。回执保存前刷新不保证恢复该关联。切换分支或卸载仅断开观察。提交期间发送按钮禁用；唯一匹配后才显示停止按钮，停止前再取快照确认权限和版本。

本地 Chrome 模拟接口验收覆盖首发与重新生成后的刷新、停止、完成后重读正文和固定父消息续发。模拟验收不代表已在真实 API、Worker 与供应商之间完成端到端验证。

### 8.18 P1.6.3 联调与旧入口下线

升级时先暂停旧客户端提交，等待旧进程中的生成任务结束，再按 §8.15 准备迁移、检查点和 Worker，同步部署 API 与前端。旧版生成、取消、活跃流查询和按流 ID 订阅不再提供。会话列表与详情按当前用户、会话下是否存在未关闭 Turn 返回 `has_active_run`，包括非当前分支的任务。

本地隔离联调使用 Chrome、前端构建产物、FastAPI、PostgreSQL、独立 Worker 和 LangGraph，模型使用可控替身。验收覆盖刷新重订阅、浏览器离线期间完成后重新加载、重新生成与版本切换、续发取消后拒绝迟到结果。模型在途时强制退出 Worker，并在测试库加速租约到期，重启后应记录 `unknown` 并进入 `interrupted`，不再次调用模型。

### 8.19 P1.7 普通聊天流式输出

独立 Worker 通过模型客户端的异步流执行普通聊天。首个非空正文片段在同一事务创建或复用助手消息、关联 Run、确定路径并记录相应事件。后续每批校验租约并原子追加正文和事件，不改变控制版本。事件边界不保证对应单个供应商分片或 token。原始推理和响应元数据不进入公有事件。图只保存最终成功回答。

页面以快照及其水位为起点，按消息 ID 累积正文，仅投影到可见路径上的开放消息。关闭页面不取消执行。取消保留已提交内容并封为 `cancelled`；中途异常、DeepSeek 缺失结束标记或执行中崩溃接管时，已有正文封为 `partial`，不拼接重试。Fork 复制范围含开放消息时返回 `409 fork_path_unsealed`。

#### P1.7.1 思考状态与公开摘要

若正文前收到推理信号或公开摘要，首次信号即提前创建同一条助手消息。仅记录 `thinking_started_at`，在首段正文或提前封存时固定 `thinking_ms`，两者通过会话消息的 `response_metadata` 恢复。计时从首次信号开始，不包含模型排队时间。没有推理信号时仍按首段正文创建消息。

OpenAI 兼容流的 `delta.reasoning_summary` 作为公开摘要，按 `message.delta` 的 `reasoning_summary` 通道追加，并由消息快照和历史记录恢复。仅 DeepSeek 适配器的 `delta.reasoning_content` 另存到会话消息的同名字段，通过已授权的会话消息接口读取，不混入公开摘要、Runtime 事件、快照或图输出。其他通用推理信号仅触发计时。正文开始时自动折叠，无展示文本时只显示耗时。旧记录无法补回未保存的内容。

### 8.20 P1.8 独立 Worker 部署

仓库根目录执行 `bash scripts/start-runtime-worker.sh --check` 只做预检，`--setup-checkpoints` 显式初始化检查点，`--run` 才领取任务。三者都不代替 Alembic 迁移。部署顺序、反向代理及真实供应商验收见[后端说明](../backend/README.md#runtime-chat-deployment)。模拟分片与故障测试不能替代真实模型验收。

### 8.21 P1.9 模型推理能力与控制

模型配置接口的 `reasoning_capabilities` 按模型名称返回 `profile` 和 `choices`。自动识别只覆盖已知模型；自定义网关可在模型设置中按模型选择适配方式，保存为 `provider_options.reasoning_profiles`，例如 `{"reasoning_profiles":{"local-model":"deepseek"}}`。该配置不转发给 SDK。`none` 与 `fixed` 不显示选择器；它们声明没有可调选项，不强制改写高级参数。能力声明不是在线探测，需确认实际网关支持。

四类普通聊天输入均可选填 `reasoning`。省略表示沿用现有高级配置和供应商默认值；显式选择覆盖相关推理参数。DeepSeek 支持 `off/low/high/max`，OpenAI effort 预设支持 `low/medium/high`，Qwen 和 Ollama 开关预设支持 `off/on`，Anthropic 预算预设支持 `off/budget`。仅 `budget` 同时要求整数 `thinking_budget`（1024 至 7168），须小于已配置的最大输出。预算模式总输出上限取已配置上限与 8192 的较小值。选项不兼容时受理返回 422，不派发任务。

选择器按配置和模型分别记住当前页面的选择，刷新后回到 Default。受理时固定供应商、适配方式和推理请求参数到内部 Turn 输入，不复制完整模型配置。执行前校验供应商一致，覆盖仅作用于本次调用。未指定新字段时保持旧命令摘要。已受理的旧 Turn 不追补。强度与展示分离，推理开关不保证返回公开摘要；没有摘要的计时信息没有展开操作。

### 8.22 P1.10 聊天执行与维护

会话服务只负责会话与消息树操作，旧内存流、进程内锁和生成入口已移除。首次思考信号、首段正文立即提交；其余分片按 50 毫秒窗口或 64 片合并，以先到者为准。上游停顿不取消读取，正常结束或上游报错先提交尾批。进程崩溃、取消或租约失效时仅保证已提交内容可恢复。窗口不包含数据库提交或网络传输耗时。

按用户清理已关闭满七天的普通聊天时，在同一数据库事务删除公开事件、根 Run 检查点引用和对应线程的保存器数据。保留快照、消息和回执，开放任务不参与。不会扫描已删除 Turn 的孤立线程。未默认启用定时清理。预览与执行见[维护说明](../backend/README.md#expired-chat-data)。

### 8.23 P1.11 聊天并发派发与接管

独立 Worker 在同一短事务内按创建时间和 Turn ID 选取普通聊天，使用 `FOR UPDATE OF runtime_turns SKIP LOCKED` 跳过已锁任务，校验并提交租约后再连接检查点库。锁定的队首不阻止后续任务领取，不保证严格完成顺序。

若 Worker 在领取后、创建 Step 前退出，租约过期后可由新一代继续。执行前在 Turn 锁内复核仍无步骤，创建模型 Step 的事务提交后才可能请求供应商。已有模型 Step 的任务仅走检查点与执行记录核对，未知结果不重放。此约束不保证外部模型恰好调用一次。

隔离库回归：在 `backend/` 安装 `.[runtime]` 并迁移至 head 后设置同库的 `ORBIT_TEST_DATABASE_URL`，运行 `python -m pytest tests/test_runtime_acceptance.py -k dispatch_contention`。测试要求没有其他开放任务和外部消费者。

## 附录 A：现有协议与状态机

本附录为迁移前的历史记录。旧流模块已删除，文中源码路径和行号以 `0249a4c` 为准，当前行为见第 8 节。

**代码基线：`0249a4c`，静态盘点。** 范围从聊天请求、附件和模型调用，到消息落库、SSE 订阅、前端呈现与分支恢复。不含登录、主题等独立功能。下面的转换是从写入点归纳的行为，不代表服务端已有统一的状态转换校验器。

**目前统一的是聊天生成路径，不是执行生命周期。** 四个生成入口共用助手占位消息、进程内流和后台 producer。尚无独立的 Turn、Run、Step、Attempt 或检查点记录。`runs.py` 是启动逻辑；`has_active_run` 不是对 Run 表的查询。

### A.1 一次请求穿过哪些协议

| 边界 | 当前契约 | 定义与消费位置 |
|---|---|---|
| 浏览器 → HTTP | JSON 请求；生成请求直接返回 SSE，其他操作返回资源或路径快照。HTTP 错误使用状态码与 `detail`。 | [路由](../backend/app/api/v1/conversations.py) · [请求与响应模型](../backend/app/schemas/conversation.py) · [前端 API](../frontend/src/api/conversations.ts) |
| 消息树 → 模型 | 摘要作为系统消息；历史只保留 `completed / partial` 且有内容的受支持角色。`tool` 消息以 `langgraph_message_id` 或消息 ID 填充调用 ID，助手转换只带内容，不能据此还原完整调用链。 | [LLMClient](../backend/app/services/llm_client.py#L155) · [OpenAI 适配器](../backend/app/services/llm/providers/openai_provider.py#L87) |
| 模型 → producer | 原生流与 LangChain `astream` 两条路径，归一化为正文、推理增量、用量、元数据和结束原因；没有统一的工具请求增量。用量与元数据随消息保存，不是独立事件。 | [Provider](../backend/app/services/llm/providers/base.py) · [流转换](../backend/app/services/llm_client.py#L71) · [消费端](../backend/app/services/conversations/stream_run.py#L344) |
| producer → SSE | `StreamEventRecord` 存在进程内，转换为 `ConversationStreamEvent` 后编码；事件名为字符串，载荷为字典。 | [内存流](../backend/app/services/streaming.py#L12) · [事件转换](../backend/app/services/conversations/stream_run.py#L567) · [SSE 编码](../backend/app/api/v1/conversations.py#L323) |
| SSE → 浏览器 | `fetch` 解析 `event` 和 `data`，JSON 解析后断言为手写联合类型。Hook 分别更新本地连接、会话列表和可见消息缓存。 | [解码](../frontend/src/api/conversations.ts#L45) · [事件类型](../frontend/src/api/types.ts#L196) · [事件处理](../frontend/src/hooks/useConversations.ts#L373) |

[后端枚举](../backend/app/models/enums.py) 声明了 `ChatMode / MessageRole / MessageStatus / ExtractionStatus / BindStatus`，但没有成为全链路校验来源。例如 `MessageRead.role/status` 为必填 `str`，前端 `Message.status` 为可选字面量联合；`chat_mode` 的 `agent / tool` 选项也不代表已有 Agent 循环。

### A.2 请求、身份与幂等

路径相对 `/conversations`，`C` 为会话 ID，`M` 为消息 ID，`S` 为流 ID。

| 方法与路径 | 当前作用 | 响应 |
|---|---|---|
| `POST /messages/stream` | 新建会话、用户消息和助手占位，另起标题任务 | SSE，先 `conversation.created` 再 `message.created` |
| `POST /{C}/messages/stream` | 在选定父节点下创建用户消息和助手占位 | SSE，`message.created` 含两条消息 |
| `POST /{C}/messages/{M}/edit/stream` | 新建用户版本与对应助手，不覆盖原分支 | SSE，`message.created` 含两条消息 |
| `POST /{C}/messages/{M}/regenerate/stream` | 复用用户问题，新建助手版本 | SSE，`message.created` 只有助手 |
| `GET /{C}/messages` | 读当前可见路径，不是全树执行记录 | `MessageRead[]` |
| `POST /{C}/messages/{M}/switch` | 沿目标子树的 `active_child_message_id` 恢复路径 | `active_leaf_message_id, messages` |
| `POST /{C}/messages/{M}/fork` | 复制当前可见路径到目标节点，重建父子关系 | `201`，新会话与复制消息 |
| `GET /{C}/messages/{M}/active-stream` | 助手直接定位，其他角色沿选中路径找叶节点 | `conversation_id, message_id, assistant_message_id, stream_id` 或 `404` |
| `GET /{C}/streams/{S}` | 重新订阅已有流，不启动生成 | SSE，从内存日志开头回放 |
| `POST /{C}/messages/{M}/cancel` | 请求停止指定助手生成 | `202` 和 `MessageRead`，未必已终止 |

- **三种顺序不能互换。** `sequence_no` 是会话内消息序号，父子指针决定可见路径；`stream_id = stream_{assistant_message_id}`；`seq` 是该流从 1 开始的事件序号。前端 `streamKey` 还可能是请求发出前的临时键，收到助手 ID 后才替换。`thread_id` 是会话预留标识，不是已保存的恢复点。
- **幂等范围是消息分支。** 已有会话发送、编辑按会话、父节点和可选 `idempotency_key` 查重；重新生成的[服务层查找](../backend/app/services/conversations/base.py#L137)还匹配来源助手和 `revision_type=regenerate`，而[数据库唯一索引](../backend/app/models/message.py#L60)不包含这两项。命中且流仍在内存时返回原流，流已清理则返回 `409`，并非永久回执。首发先建新会话再写消息键，没有跨新会话去重。前端每次发起操作生成新键，手动再点一次不等于复用原请求。
- **数据库与内存分两步写。** 先提交消息及会话指针，再创建流、写首帧、启动 producer。数据库已有 `streaming` 占位并不能证明执行器仍存活。

依据：[生成入口](../backend/app/services/conversations/runs.py) · [查重](../backend/app/services/conversations/base.py#L104) · [分支与 Fork](../backend/app/services/conversations/branch.py) · [消息索引](../backend/app/models/message.py)。

### A.3 SSE 事件清单

每帧 `id: {stream_id}:{seq}`，`event: 事件名`，`data` 为带 `stream_id, seq, event_id` 的扁平 JSON 对象。没有版本、Turn 游标或统一错误对象。下面列出全部 9 个事件名，载荷省略三个公共字段。

| 事件 | 附加载荷 | 触发条件 |
|---|---|---|
| `conversation.created` | `conversation` | 新会话首发 |
| `conversation.updated` | `conversation` | 异步标题生成并保存成功，流仍可写时 |
| `conversation.run_state_changed` | `conversation_id, has_active_run` | 收尾重算发现布尔值变化；不是每次启动和结束都成对广播 |
| `message.created` | `assistant_message, user_message?` | 助手占位已创建，重新生成不带用户消息 |
| `message.reasoning_delta` | `message_id, delta` | 非空推理片段 |
| `message.delta` | `message_id, delta` | 非空正文片段 |
| `message.completed` | `message` | 正常结束且有正文 |
| `message.failed` | `message` | 失败，消息本身可能是 `failed` **或** `partial` |
| `message.cancelled` | `message` | producer 处理取消后发出；无流兜底路径没有此帧 |

正常收尾先重算会话标记，必要时发 `conversation.run_state_changed`，再发消息终帧。标题任务独立提交，不能依赖其相对顺序。没有独立的 `stream.closed` 事件；传输 EOF 也不能证明消息成功。

### A.4 实际存在的状态机

| 对象 / 事实来源 | 现有转换 | 不能据此推断 |
|---|---|---|
| **助手消息** · [数据库写入](../backend/app/repositories/conversation.py#L298) | 创建为 `streaming`，收尾写 `completed / partial / failed / cancelled`；用户消息直接 `completed`。 | `partial` 不是仍在执行；重新生成不是把旧消息改回 `streaming`。 |
| **会话摘要** · [聚合查询](../backend/app/repositories/conversation.py#L92) | 创建助手时置 `true`，收尾按整个会话是否存在 `streaming` 助手重算 `has_active_run`。 | `true` 不表示当前可见分支正在生成，也不表示浏览器已连接。 |
| **分支选择** · [路径操作](../backend/app/services/conversations/branch.py) | 发送、编辑、重新生成改变选中子节点与叶节点；切换恢复选中路径；Fork 复制消息，不复制 producer。 | 切换不是取消；复制消息状态不等于复制运行时。 |
| **服务端流** · [内存 Store](../backend/app/services/streaming.py#L115) | 创建即活跃，取消信号独立；完成后 `is_active=false`，保留 30 秒供回放，后续访问时清理。 | 保留期内能找到流不代表仍在执行；服务重启不保留日志。 |
| **浏览器连接** · [streamManager](../frontend/src/lib/streamManager.ts) | 新请求 `connecting → streaming`，重订阅可直接 `streaming`；收到终帧标为 `completed / failed / cancelled` 后移除。断连或淘汰也可直接移除。 | 本地 `receiving` 只反映连接；最多 5 个本地句柄不是服务端任务并发上限。 |
| **文件上传** · [前端 Hook](../frontend/src/hooks/useConversations.ts#L707) | `pending → uploading → ready / error`，未就绪文件可重试。 | `ready` 表示已取得文件记录，不保证文本提取成功。 |
| **文件绑定与提取** · [文件服务](../backend/app/services/file_service.py) · [提取任务](../backend/app/services/files/extraction.py) | 绑定可从 `pending` 或 `bound` 开始，预上传可转 `bound`，软删除为 `deleted`。提取独立，等待逻辑识别 `pending / processing`，结果为 `success / failed / skipped`。 | 声明了 `processing` 不保证每次都实际写入该中间态；文件失败不等于模型失败。 |

### A.5 同一操作在各层的不同结果

| 情况 | 服务端持久化与流 | 浏览器行为 |
|---|---|---|
| 模型异常，已有正文或推理 | `LLMClientError` 分支保存 `partial`，仍发 `message.failed`。仅有推理而无正文也走此路径。 | 连接记为 `failed`，可见消息使用回传的 `partial`；后续构建上下文仍需通过非空内容检查。 |
| 已有助手 ID，点击停止 | 有流时先发取消信号，`202` 可仍是 `streaming`；无流时直接落 `cancelled`；已终止则返回原消息。 | 请求成功后先将缓存标为 `cancelled`，未使用回执中的实际状态。 |
| 尚无正式助手 ID，点击停止 | 没有按消息 ID 发取消命令；服务端可能已接受请求。 | 仅中止本地请求，不能确认服务端停止。 |
| 刷新或切回分支，流仍在 | `active-stream` 定位后全量回放，再接实时队列；没有 `after` 或 `Last-Event-ID` 增量恢复。 | 以 `has_active_run` 和可见 `streaming` 助手为入口；已有本地句柄则恢复缓存。解析器不按 SSE `id` 续传。 |
| 进程重启，仍有 `streaming` 占位 | **查询** `active-stream` 发现运行态缺失时，写 `failed`、重算会话标记并返回 `404`；不是启动时自动恢复。 | Hook 根据两条中文错误文本决定是否刷新会话及消息缓存。 |

依据：[取消与缺流处理](../backend/app/services/conversations/stream_run.py#L53) · [失败分流](../backend/app/services/conversations/stream_run.py#L604) · [保留时间](../backend/app/services/conversations/base.py#L31) · [停止与恢复](../frontend/src/hooks/useConversations.ts#L982)。

### A.6 整合前需要保留的区别

1. **内容、执行、连接分别判定。** 不可将 `Message.status`、`ManagedStreamStatus`、`has_active_run` 合并成一个枚举。特别是 `partial`、本地断开和取消已受理没有一一对应的 Run 终态。
2. **操作与重放分别判定。** 首发、编辑、重新生成、重复提交、重订阅、故障恢复的身份不同。现有回放只读事件，不能承担恢复图执行的职责。
3. **消息树与执行树分别判定。** 旧消息可证明内容和分支，不能反推出工具调用、子 Agent、重试次数或检查点。历史记录缺失的执行信息应保持未知。

[已有后端用例](../backend/tests/test_conversation_refactor.py)覆盖了生成入口、首帧、带附件编辑、重新生成复用流和缺流失败等路径。整合前优先补齐的行为样本是：`partial` 与失败终帧并存、取消与完成竞争、同会话两分支先后收尾、流过期后重复提交、首帧前断开，以及刷新后的全量回放。每个样本分别记录 HTTP、SSE、数据库和前端缓存结果。

<a id="runtime-gap"></a>

## 附录 B：切换决策与验收

**保留产品能力和历史数据，不维持两套通信协议。** 附录 A 是替换前的代码基线，不是客户端支持承诺。下列决策已确认，实现和验收尚未完成。

### B.1 状态冲突时，分别看什么

| 要回答的问题 | 旧依据 | 新依据与处置 |
|---|---|---|
| 用户正在看哪条路径？ | `parent_message_id / active_child_message_id / active_leaf_message_id` | **保留**消息树。切换仅改变可见路径，不切换执行租约或恢复点。 |
| 这条回答留下了什么？ | `Message.status`、正文、附件 | **保留**消息状态。`streaming` 是开放输出；`completed / partial / failed / cancelled` 为封存结果。以 `message.finalized` 引用的消息为准。 |
| 请求是否完成？ | 助手终帧、连接结束等间接信号 | **替换**为根 Run 状态。在线读 `run.status_changed`，重连读 Turn 快照；`turn.closed` 封闭日志，EOF 不改变状态。 |
| 会话内还有任务吗？ | 任一助手 `streaming` | **替换**为关联该会话的非终态根 Run 是否存在，包含 `pending / running / waiting / interrupted / cancelling`。不按子 Run 重复计数，不限定可见分支。 |
| 哪个操作需要处理？ | 无对应实体 | **新增** Run 树、Step、Attempt、审批与恢复点。`waiting` 查等待项，`interrupted` 查可恢复动作；不能靠重订阅解除。 |
| 本机是否在接收？ | `ManagedStreamStatus`、`receiving` | **保留**为本地连接状态。断网、淘汰句柄、切页不能关闭 Run；连接状态不得写回服务端执行状态。 |
| 附件是否可用？ | 上传、绑定、提取三种状态 | **保留**独立状态。上传成功不保证可读；作为步骤输入时另记该步骤使用的文件版本和处理结果。 |

**反例：** 同一会话的 A 分支落库 `partial` 并失败，B 分支正在等待审批，浏览器已经断开。此时 A 的回答有部分内容、A 的根 Run 为 `failed`、B 为 `waiting`、会话 `has_active_run=true`、本地 `receiving=false`。这些值同时成立，不应互相覆盖。

### B.2 一次切换的范围

| 附录 A 中的能力 | 切换后唯一入口 |
|---|---|
| 首发、续发、编辑、重新生成四个流式 POST | `turn.create` 的四种输入（§3.1），先取回执再订阅。 |
| `active-stream`、按流 ID 订阅、按助手取消 | 会话任务摘要、Turn 快照与游标订阅（§5）、`turn.cancel`（§3.2）。 |
| 可见消息、切换、Fork | 保留会话资源操作，增加路径版本与封存检查。 |
| `conversation.created / updated / run_state_changed` | 创建回执返回会话 ID；标题从会话资源刷新，活跃状态按根 Run 聚合。不向已关闭的 Turn 追加标题事件。 |
| `message.created / reasoning_delta / delta` | 按消息 ID 创建输出、分通道追加正文或公开摘要（§4.1），不转发私有推理。 |
| `message.completed / failed / cancelled` | 每条输出各自 `message.finalized`，整个 Turn 只发一次 `turn.closed`。 |
| `stream_id:seq`、临时句柄、`idempotency_key` | 分别由 Turn 游标、本地订阅句柄、主体范围的 `command_id` 承担。历史键不转换为新命令，不建旧键映射。 |

### B.3 D1–D6 决策与验收场景

| 决策 | 输入或竞争条件 | 必须观察到的结果 |
|---|---|---|
| D1 原子首发 | 并发重发相同命令；另测事务中途失败 | 成功只建一份会话、输入、Turn 和根 Run，回执一致；失败不留空会话或待派发工作。 |
| D1 固定节点 | 页面甲提交编辑，乙先切换分支 | 新版本仍在甲指定的原节点旁，乙的选择不变。编辑历史消息不伪造来源 Run。 |
| D2 按路径订阅 | A 运行、B 等待审批，刷新 A | 两个任务均可发现，只自动订阅 A；B 显示待审批数。A 完成后会话仍活跃。 |
| D3 先提交者生效 | 取消与完成分别先提交 | 等待时显示“正在停止”；最终一个根终态、一次 `turn.closed`。完成先提交时不得改写回答。 |
| D4 只复制已封存路径 | 分别从生成中助手、其前一节点 Fork | 前者 `409 fork_path_unsealed`，后者成功；两者均不取消或复制执行。 |
| D5 统一客户端 | 同一任务多输出、一次审批、断线重连 | 只消费 v1 信封，按消息 ID 分开呈现；`partial` 不覆盖其他回答。重连不重复正文、审批或工具调用。 |
| D6 日志与去重分离 | 运行超过 7 天；关闭后第 8 天从头补读并重发命令 | 未结束日志完整；过期游标返回 `410`，最终快照仍可读。同命令返回原回执，异载荷 `409`，均不重新派发。 |
