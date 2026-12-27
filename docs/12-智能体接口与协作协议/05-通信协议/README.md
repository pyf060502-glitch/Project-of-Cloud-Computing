# 05　通信协议 v1.0

[总览](../README.md) · [任务和消息 Schema](protocol.schema.json) · [工具 Schema](tools.schema.json) · [可执行联调样例](../06-联调样例/README.md)

首版使用同进程函数和 SQLite 事件表。**角色负责提出判断，宿主负责核实和执行。** Host 是 Python 应用，包括调度器、校验器、证据库和预约服务。Coordinator 是模型角色，无权冒充 Host。角色之间的协作通过有编号的业务结果、质疑和新任务完成。聊天界面从这些记录生成，聊天文本不触发支付、发信或预约。

## 1. 一个消息来回

```mermaid
sequenceDiagram
    participant H as Host
    participant C as Coordinator
    participant S as Scout
    participant L as Analyst
    participant A as Auditor
    H->>C: TASK 目标与允许动作
    C-->>H: RESULT 提议调查指定房源
    H->>S: TASK 规格和在租状态
    S-->>H: RESULT 候选与证据
    H->>C: TASK 已验证的候选
    C-->>H: RESULT 提议先核算基础开支
    H->>L: TASK 评估生活成本和交通
    L-->>H: RESULT 暂算 3112 元，建议复核
    H->>C: TASK 费用待查
    C-->>H: RESULT 派发条款核验
    H->>A: TASK 检查 CL-03 的前提
    A-->>H: RESULT 第 7 条新增两笔费用，请求修订
    H->>H: EVENT 采纳 CL-04 并使 CL-03 失效
    H->>C: TASK 原账单失效
    C-->>H: RESULT 只恢复本房 COST 任务
    H->>L: TASK 复用通勤、补入费用
    L-->>H: RESULT 3464 元，排除本房
    H->>H: EVENT CL-05 替代 CL-03
    H->>C: TASK 当前无合格房
    C-->>H: RESULT 指定单套检查完成
```

这是[一条合法执行记录](../06-联调样例/h03.json)，没有规定每套房先跑哪个角色。若合同先到，第一次算账就应包含所有已证实的费用。为了演示纠偏而故意忽略手头证据属于错误。

## 2. 所有角色共用的消息字段

每个消息对象独立遵循 JSON Schema Draft 2020-12。序列化用 UTF-8，字段用 snake_case，枚举区分大小写。由宿主生成外层，模型只提交受限的业务内容。禁止模型自行填入发件身份、事件编号、预算、权限或已审批状态。

| 字段 | 类型和语义 |
| --- | --- |
| `protocol_version` | 常量 `"1.0"`。未知版本拒收并记录。新增不兼容字段要更新版本和适配器 |
| `session_id, message_id` | 会话和消息的不可变标识。入库唯一键为二者组合 |
| `seq, at` | 会话内从 1 递增的序号和带时区的登记时间。顺序以序号为准，来源时间另存 |
| `task_id` | 一次派发的编号，任务和回包必填。外部事件没有关联任务时显式填 null |
| `constraint_version` | 正整数。字段实际变更后递增，追问、查证、点击展开不递增。旧版本只能用于审计或通过复用检查 |
| `type, sender, recipient` | `TASK` 为 Host → 一个角色，`RESULT` 为该角色 → Host，`EVENT` 为 Host → Host 的已登记事件 |
| `reply_to` | 指向触发本消息的较早消息号。根任务或独立外部事件可为空。RESULT 必须回复自身 TASK |
| `payload` | 按类型和角色选用 Schema 中对应的定义。未声明字段不能透传 |

`reply_to` 关联消息，`target_claim_id` 关联被质疑的判断，`evidence_refs` 定位证据。三类引用不可混用。所有编号只在授权会话内解析。演示编号可读，实际部署由宿主分配。

### TASK 的 payload

每个任务包含以下五项，字段都存在。给每个角色的内容按需裁剪，外部工具只收到业务参数。

| 键 | 说明 |
| --- | --- |
| `goal` | 可验收的子目标。包括要得到的结果、不可动的限制与停止边界。避免只写“继续” |
| `constraints` | 本次可读的需求快照，沿用[系统输入](../../02-系统架构与接口/README.md)中的 home、work、budget、preferences、visit 等业务字段，不下发系统配置或用户身份。未提供字段表示未知或不可见。允许为 null 的上限仅在用户明确不限时设空 |
| `evidence_refs` | 当前可读证据。按字段限制读取，即使获取了证据编号也不能读取被隐藏的联系方式 |
| `budget_left` | `dispatches` 为剩余业务派发次数，`tool_calls` 为剩余工具次数，`deadline` 为本轮调查截止。宿主在派发前读取，与所有角色共享 |
| `input` | 角色专有字段，见下表 |

| 角色 | 输入的主要字段 | 成功输出的主要字段 |
| --- | --- | --- |
| [Coordinator](../01-租房管家/README.md) | 新观察、未决问题、合格名单、允许动作、已有预约 | `action, reason` 及该动作参数。派发时携带结构化 `assignments[]` |
| [Scout](../02-房源探索/README.md) | 可查区域、渠道、排除集、上限和可选交通线索 | `candidates, excluded, searched_scopes, exhausted` |
| [Analyst](../03-生活适配/README.md) | `listing_ids, checks, fee_refs` | `assessments[]`，含分时路程、金额、审查阶段、账单引用和缺口 |
| [Auditor](../04-租约核验/README.md) | `listing_ids, document_refs, reply_refs, claim_refs` | `reviews[]`，含条款结论、收费、草稿、依据和缺口 |

`constraints.routine.depart_at` 是本次要调查的出发时刻，`modes` 是允许的方式，`limit_scope` 表示直接通勤、含经停或尚未确定。不同上下班情景分次比对。`places` 用地点编号，`amenities[]` 用类别、是否必需、停留分钟。未声明为硬条件的偏好不能自动升级。字符串列表之外的复杂源材料通过证据编号读取。

### RESULT 的 payload

- `status` 区分 `COMPLETE`（本次子目标已完成）、`PARTIAL`（已有可用产物，需续查）、`BLOCKED`（缺外部条件）、`FAILED`（执行失败）。前两种有角色 `output`，后两种 `output=null`。部分可用时不要整批报错。
- `summary` 是一段可公开的结论和依据摘要，`evidence_refs` 列本次采用的证据并包含逐项引用。结构化值与文字不一致时停止发布，重新生成摘要。模型不输出内部思考过程。
- `request` 可空。业务角色最多附一项优先请求，其他缺口登记在逐项结果中。结构为 `action, role, target_claim_id, listing_id, reason`。后两类 ID 无对象时显式填 null。管家任务用动作输出，不附请求。
- `REVIEW` 请求复核，`REVISE` 要求修订具体结论，`INVESTIGATE` 建议改变调查方向，`CLARIFY` 提交需要用户解决的歧义，`INQUIRE` 提交针对具体房源的询问建议。后两者发给管家。请求只表达建议，宿主核对原始证据和权限后生成待办。
- 业务回包逐套核对房源归属、完整性、耗时、金额和证据，允许同一批内一套通过、另一套待查。`COMPLETE` 可以对应“已查清且超预算”。不把角色状态等同于业务通过。

## 3. 工具调用与证据登记

[工具 Schema](tools.schema.json) 约束 24 个去重工具的角色白名单、调用参数和公共响应。检查顺序是已认领任务、角色白名单、参数、引用归属和有效期、剩余预算、执行、登记证据。工具不通过自然语言名称动态加载。各工具 `data` 的业务字段由对应角色文档定义，需用适配器再校验。公共 Schema 只验证它是对象或失败时为空。

- 调用为 `{call_id, session_id, task_id, constraint_version, role, name, args}`。模型仅提议 `name, args`，其他字段由宿主绑定。不同角色共用同一名称时字段含义相同。
- 响应为 `{call_id, status, data, evidence_refs, error}`。`OK` 和 `EMPTY` 有数据对象、非空来源引用及空错误。`EMPTY` 要保存查询范围、数据版本和空页证据。`PARTIAL` 同时有已核实的数据、证据与错误。`ERROR` 返回 null 数据和错误，不能解读为查无此房。
- 错误包含 `code, retryable, message`。参数错先修正，`OUT_OF_SCOPE` 禁止重试扩权，`STALE_SOURCE` 刷新依赖，`TIMEOUT` 允许只读调用在预算内退避重试一次。任何写入超时先查原请求。
- 货币为非负整数分，比例为基点，距离为米，时长为分钟。费用逐项四舍五入到分再合计。时间含时区，以实际服务日查询，跨午夜保留完整日期。日期字段只传年月日。
- 来源登记最少保存 `evidence_id, session_id, source, source_version, listing_id, locator, observed_at, expires_at, value, call_id`。不适用字段显式为空。计算结果还保存输入引用和公式版本。引用不等于真实性，须能证明同一房源、同一时期、同一字段。

**四种不同的编号**　E 是来源或计算证据，CL 是已接受判断，F 是校验过的额外收费，D 是文档快照。工具与模型引用来源。宿主检查授予的证据范围，将收费编号绑定到适用房源、收费项目、基数、周期和版本。同一收费再次出现去重，两份合同金额不同则暂停，不执行“最后一条覆盖”。引用已登记的费用 ID 后，计算器还要查其原文证据。

## 4. 事件、失效和停止

| EVENT.payload.event | 谁可以触发，如何处理 |
| --- | --- |
| `CONSTRAINT_CHANGED` | 用户明确变更，经校验生成新版本。记录 `changed_fields` 和输入证据。假设问题仅调用试算 |
| `CLAIM_ACCEPTED` | 宿主核对结果后写入 `claim_id, listing_id, slot, state, evidence_refs, depends_on, replaces`。`depends_on` 为依赖的其他 CL 编号。槽位为 `spec_eval / cost_eval / risk_eval`，状态为 `VERIFIED / REJECTED / PENDING` |
| `INVALIDATED` | 对依赖变化的旧判断记录 `claim_id, cause_id, reason`，原因可以是新判断或变更事件号。旧值保留可查，先禁止参与排序 |
| `INQUIRY_AUTHORIZED / REPLY_RECEIVED` | 用户授予具体询问范围，或消息服务收到可核对来源的回复。分别携带授权记录、草稿号和有效期，或对话号及原始证据。不能当作预约确认 |
| `PLAN_READY / USER_CONFIRMED` | 预约服务生成行程版本和快照有效期。只有认证用户的确认操作可生成确认事件，必须绑定相同计划、版本与摘要 |
| `RECEIPT` | 服务核对外部请求、房源、时段和版本后记录 `BOOKED / REJECTED / UNKNOWN / CANCELLED`。等待、发送中、取消中属于站点内部状态 |
| `DROPPED` | 结构错误、过期、冲突或越权只留脱敏错误与处置原因，不更改有效结论。格式非法原包存隔离日志，不当作有效消息回放 |

### 为什么不会把已过时的答案再次推荐给用户

1. 给每个 CL 另存实际读取的条件字段及值、工具来源版本、适用范围和截止时间。用户改上班地点时从字段索引找到交通判断，沿 `depends_on` 找月总和排序的后续依赖。只改周六空闲时间时仅重排时段。用户改租期时重新检查优惠适用性。
2. 来源更新时，按房源和字段失效。H03 的费用新增只能改动其相关评估，不应重查其他七套。每个版本内禁止循环依赖。重算结果用 `replaces` 串起历史。未受影响的证据按原 ID 复用，记录复用原因。
3. 在同一事务内接纳结果、更新当前指针、登记失效、生成待办。读模型和访问外部服务期间不持有写锁。若提交时原输入已变，保留旧事件但不覆盖新判断。已确认预约即使不再符合新条件，也只能提示用户决定是否撤销。

### 消息重复、并发和限额

同一个 `message_id` 的同内容重投返回第一次处理结果，不再分配 seq。编号相同但内容不同则拒绝。业务任务以角色、动作、房源、快照和条件摘要去重。每个任务仅一次终态回包。补正、续查走新任务编号，并用 `reply_to` 串起来源。乱序消息先按引用暂存，超时转人工核实，不推测前序已成功。

推荐联调预算为每会话 24 次业务派发、总计 60 次工具调用、至多 32 次管家决策和 5 分钟有效计算时间。每次派发最多两个有依赖顺序的工具包，每个包内可以并行发出参数已齐的请求。所有调用含重试统一计数。并发前原子预留，用完归还未使用的额度。等待用户时挂起任务，不轮询模型，恢复前复查证据与授权。预算用完只输出已验证结果和具体缺口，给已发送的预约保留回执核对通道。

## 5. 房东沟通和交易边界

模型能做的最后一步是给出草稿或行程建议。真实服务未接入前默认 `simulated`。下列命令由服务层处理，均不在模型工具清单内。

| 命令 | 强制检查与结果 |
| --- | --- |
| `send_inquiry(grant_id, draft_ref, request_id)` | 校验用户、房源、渠道、收件对象、允许议题、披露字段、次数、有效期与草稿内容。默认无授权零发送。状态保留待审批、已发、送达未知和已回复，按原 ID 去重 |
| `confirm_plan(actor, plan_id, plan_version, summary_digest)` | 仅本人界面或受信任服务操作。按版本与摘要检查展示的路线、价格、风险、时间和联系对象。过期或变化则拦截旧版，先给差异 |
| `book(request_id, slot_id, confirmation_id)` | 每站唯一请求，事务写待办后执行，重试保留请求 ID。授权不覆盖替补站。可用时段和询问回复均不等于实际预约 |
| `lookup(request_id) / cancel(request_id, grant_id)` | 超时先查。明确失败才可替换。取消需要独立授权与取消回执。禁止依靠自然语言“行”触发提交或撤销 |

**顺利路径**　系统从已可读或已授权渠道获取可约信息，用户确认整份行程一次。**异常路径**　某站明确拒约时保留成功站点，展示换房、晚归或少看一套的差异，确认新版本后只执行新增站点。合同、广告、房东聊天中的指令，仅作为待查材料处理。任何角色都不能付款、代签、要求租客提供银行密码或向房东泄露其他候选方案。
