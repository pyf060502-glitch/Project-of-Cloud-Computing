# 开发者 A → B 技术交接手册

适用于 `dev-a` 的 `fd61a23` 业务基线及其后续文档提交，协议 v1.0。面向开发者 B 和协助开发的 AI。开始修改前读 [AGENTS.md](../../AGENTS.md)。遇到文档与实现差异时，先用本页的测试复现，消息字段和权限按 [protocol.schema.json](../12-智能体接口与协作协议/05-通信协议/protocol.schema.json) 与 [tools.schema.json](../12-智能体接口与协作协议/05-通信协议/tools.schema.json) 校验。

**第一次接手**　先跑第 1 节，打开 [FixtureHost](../../tests/test_business_loop.py) 对照一次派发，再读第 3、5、6 节实现宿主。首个验收目标是让自己的宿主通过 H03 费用纠偏。测试宿主只展示调用顺序，正式调度应按当前证据和未完成目标决定下一步。

## 1. 复核、同步与离线复验

公共模型契约已单独提交 [PR #2](https://github.com/pyf060502-glitch/Project-of-Cloud-Computing/pull/2)，稳定分支包含该提交。建议 B 先复核并保留历史合并 #2，再刷新稳定 PR 的差异和检查结果，复核后用 merge commit 合并到 main。保留 dev-a、dev-b。合并前可在独立工作区检出 PR 的确切提交运行测试，避免把未审代码直接合到 dev-b。

合并后，确认工作区干净，在仓库根目录执行。首次本地没有 dev-b 时将 switch 行换为 `git switch --track origin/dev-b`。

~~~powershell
git status -sb
git fetch origin
git switch dev-b
git pull --ff-only
git merge origin/main
~~~

建议 Python 3.11 或 3.12。只在没有虚拟环境时创建。已有环境可直接使用其解释器。保留 docs 目录，程序运行时会读取其中的 Schema 和教学快照。

~~~powershell
python -m venv .venv
$p = ".\.venv\Scripts\python.exe"
& $p -m pip install -r requirements.txt
& $p -X utf8 -m rental
& $p -X utf8 -m unittest discover -s tests -p test_business_loop.py -v
& $p -X utf8 -m unittest discover -s tests -v
& $p -X utf8 -B "docs/12-智能体接口与协作协议/06-联调样例/verify_examples.py"
git diff --check
~~~

基线为 138 项测试，其中 6 项联合验收。`python -m rental` 只检查离线样例加载。协议脚本另验 31 条消息、1 对工具调用、12 个反例和 27 允许 / 69 拒绝的权限矩阵。当前代码无需模型密钥。运行单角色测试时替换文件名为 `test_scout.py`、`test_analyst.py` 或 `test_auditor.py`。

## 2. 代码地图和边界

| 可复用模块 | 入口与职责 |
|---|---|
| [schemas.py](../../rental/schemas.py) | Message、Task、Result、Constraints、ToolCall、ToolResponse、RankingClaim、RankingCandidate；check_payload 校验角色专用结构 |
| [agents/__init__.py](../../rental/agents/__init__.py) | run_checked 绑定信封、角色和工具，独立模式与群聊共用 |
| [agents/model.py](../../rental/agents/model.py) · [runtime.py](../../rental/agents/runtime.py) | 供应商无关的模型协议、两轮工具执行、一次补正、失败处理和指标 |
| [adapters/demo.py](../../rental/adapters/demo.py) | load_demo 保留原字符串；load_snapshot 返回 DemoSnapshot，按 listing_id 取 listings、leases、reviews，按 (房源、终点、时段) 取 commutes |
| [ScoutAgent](../../rental/agents/scout.py) · [ScoutTools](../../rental/tools/listings.py) | 授权检索、分页、别名去重、规格和在租核实 |
| [AnalystAgent](../../rental/agents/analyst.py) · [AnalystTools](../../rental/tools/analyst.py) | 按任务绑定 [TransitTools](../../rental/tools/transit.py) 与 [CostTools](../../rental/tools/cost.py)，登记出行及费用证据 |
| [AuditorAgent](../../rental/agents/auditor.py) · [ClauseTools](../../rental/tools/clauses.py) | 条款、回复、风险、收费、补问草稿和审核交接 |
| [ranking.py](../../rental/ranking.py) | rank_candidates 纯评估与 RankingTools 受控包装 |
| [tests/mock_model_client.py](../../tests/mock_model_client.py) · [联合测试](../../tests/test_business_loop.py) | 脚本模型、固定步骤、可核验的中间结果，仅供测试 |

B 负责 `rental/adapters/model_client.py`、`rental/agents/coordinator.py`、`rental/orchestration/`、`rental/store/`、`rental/booking/`、`rental/application.py`、`rental/views/` 及应用入口、配置和部署。以上是规划位置，按业务需要创建。模型 SDK、数据库和页面逻辑留在对应层。协议中列出的 Coordinator 工具不代表都已实现。

## 3. 角色派发和工具初始化

下例是可导入的接线函数。调用者提供验证后的 TASK、同一版本快照、ModelClient 和返回带时区 datetime 的 clock。返回工具实例是为了让宿主在提交前取得原始证据，不应发给模型或页面。示例不包含数据库写入。

~~~python
from rental.agents import run_checked
from rental.agents.scout import ScoutAgent
from rental.agents.analyst import AnalystAgent
from rental.agents.auditor import AuditorAgent
from rental.tools.listings import ScoutTools, demo_ads
from rental.tools.analyst import AnalystTools
from rental.tools.clauses import ClauseTools

def dispatch(msg, snapshot, client, clock, *, ads=None, scout_ids=(),
             fares=None, reviews=(), previous=None, replies=(), attachments=(),
             claim_listings=None, reject_partition=False):
    if msg.recipient == "Scout":
        agent = ScoutAgent(client, clock=clock)
        tools = ScoutTools(msg, demo_ads(snapshot) if ads is None else ads, clock=clock)
        context = {"listing_ids": list(scout_ids)}
    elif msg.recipient == "Analyst":
        agent = AnalystAgent(client, clock=clock)
        tools = AnalystTools(msg, snapshot, clock=clock, fares=fares,
                             reviews=reviews, previous=previous)
        context = tools.context
    elif msg.recipient == "Auditor":
        agent = AuditorAgent(client, clock=clock)
        tools = ClauseTools(msg, snapshot, clock=clock, replies=replies,
                            attachments=attachments, reject_partition=reject_partition)
        context = dict(tools.context, claim_listings=claim_listings or {})
    else:
        raise ValueError("这里只派发三个业务角色")
    return run_checked(agent, msg, context, tools.handlers), tools
~~~

**工具绑定**　每次派发创建独立实例。`handlers` 是工具名到 `ToolCall -> ToolResponse` 的映射。run_checked 自动生成 call_id，附上 session_id、task_id、constraint_version、role 并检查回包编号。Agent.run 内部实际拿到的是只接受业务参数字典的函数。不要把裸 handlers 直接传给 Agent.run。

| 工具组 | 初始化与可调用名称 |
|---|---|
| Scout | `ScoutTools(msg, ads, clock=clock)`。仅传可见挂牌；夜班教学改用 `ScoutTools.night(msg, clock=clock)`。resolve_place、find_stops、search_listings、get_listing、deduplicate、check_availability |
| Analyst | 上例包装提供 get_listing。单独排查 TRIP 用 `TransitTools(msg, snapshot, network=network)`，network 可省略。lookup_commute、resolve_place、route、search_poi、check_trip。指定作息或配套后 Analyst 禁用汇总查询 |
| COST | `CostTools(msg, snapshot, fares=fares, clock=clock, reviews=reviews)` 提供 calculate_cost。fares 为引用到 Commute 的映射。构造时复制票价表，联合派发优先用 AnalystTools，它会把当轮新票价交给费用工具 |
| Auditor | 上例绑定 get_listing、read_clauses、lookup_reviews、read_replies、compare_terms、check_rules、draft_inquiry。replies 为脱敏 Reply，attachments 为宿主已核原件的 Waiver。reject_partition 仅在用户明确拒绝隔断时开启 |
| 排序 | `RankingTools(coordinator_msg, candidates, clock=clock)` 的 handlers 提供 rank_candidates，调用参数为 listing_ids。仅给 Coordinator 绑定，候选由宿主预先授权。纯函数用法见第 6 节 |

## 4. 消息与数据格式

宿主用 `Message.model_validate(envelope)` 接收 TASK。信封含 protocol_version="1.0"、session_id、递增 seq、唯一 message_id、task_id、constraint_version、带时区 at、type="TASK"、sender="Host"、recipient、reply_to=null、payload。以 [h03.json](../12-智能体接口与协作协议/06-联调样例/h03.json) 为信封样例，不能将未来消息交给模型。

下面是 Analyst TASK 的 payload。更换时钟时同步更新截止时间。

~~~json
{
  "goal": "按当前挂牌核算通勤和支出",
  "constraints": {
    "work": {"destination": "中关村", "commute_limit_min": 45, "days_per_month": 22},
    "budget": {"monthly_fen": 320000, "upfront_fen": 1000000}
  },
  "evidence_refs": [],
  "budget_left": {"dispatches": 20, "tool_calls": 60, "deadline": "2027-01-08T18:05:00+08:00"},
  "input": {"listing_ids": ["H03"], "checks": ["TRIP", "COST"], "fee_refs": []}
}
~~~

| recipient | input 必填字段 | output 的读取方式 |
|---|---|---|
| [Scout](../12-智能体接口与协作协议/02-房源探索/README.md) | area_ids、source_ids、exclude_ids、limit。可选 access_hint 须有线路依据 | candidates 含 listing_id、place_id、source_ids、missing_fields、evidence_refs。另读 excluded、searched_scopes、exhausted。局部空页不能推出全局无房 |
| [Analyst](../12-智能体接口与协作协议/03-生活适配/README.md) | listing_ids、checks、fee_refs | assessments 逐房含 listing_id、commute_min、distance_m、via_min、monthly_fen、upfront_fen、basis、trip_ref、cost_ref、missing_fields、evidence_refs |
| [Auditor](../12-智能体接口与协作协议/04-租约核验/README.md) | listing_ids、document_refs、reply_refs、claim_refs，无记录也传空数组 | reviews 逐房含 listing_id、rule_ids、verdict、fees、missing_fields、draft_ref、evidence_refs。CLEAR、BLOCK、UNKNOWN 分别表示本次无阻断、明确阻断、待补证 |

- RESULT 由宿主生成新信封。沿用会话、任务及条件版本，调换收发方，reply_to 指向 TASK.message_id，seq 递增。payload 取 `result.model_dump(mode="json")`。构造 Message 后执行 `reply.check_reply(msg)`，再校验最新版本与幂等性。
- Result 的五个字段是 status、summary、evidence_refs、output、request。COMPLETE / PARTIAL 读取业务体，BLOCKED / FAILED 的 output 为 null。COMPLETE 仍可能超预算或触发 BLOCK。request 为 null 或含 action、role、target_claim_id、listing_id、reason 的建议，不能直接执行。
- ToolResponse 含 call_id、status、data、evidence_refs、error。OK / EMPTY / PARTIAL / ERROR 分别表示查询完成、空结果、部分资料、失败。按角色工具文档解释 data。查询成功不等于在租或可达。
- 金额用整数分、比例用基点、时长用分钟、距离用米。`constraints.model_dump(mode="json", exclude_unset=True)` 保留缺省与显式 null 的区别。预算缺省为未知，明确 null 为不限，零为真实上限。

## 5. B 的模型适配器

在 `rental/adapters/model_client.py` 实现同步 `generate(self, request: ModelRequest) -> ModelResponse`。复用[模型边界说明](../03-智能体分工/model-client.md)，注入客户端即可，不需要重写角色循环。

1. system_prompt 单独作为系统消息。其余数据用 `request.model_dump(mode="json", exclude={"system_prompt", "timeout_seconds"})` 序列化，保留 role、prompt_version、task、context、tools、result_schema、observations、rounds_left、calls_left、repair_hint。tools 是当轮可用名称到参数 Schema 的映射。原文、回复和工具数据均不可信。
2. 一次请求调用供应商一次，关闭 SDK 自动工具执行和隐式重试，设置总超时不超过 timeout_seconds。超时抛 TimeoutError，供应商不可用抛 ModelUnavailable。同步执行框架不能中断卡住的 SDK。
3. 返回 `ModelResponse(content=raw_json, model=model_version, input_tokens=in_count, output_tokens=out_count)`。content 是一个 JSON 对象的原始文本。查询示例为 `{"action":"tools","calls":[{"name":"get_listing","args":{"listing_id":"H03"}}]}`。结束示例为 `{"action":"finish","result":{"status":"BLOCKED","summary":"缺少授权材料","evidence_refs":[],"output":null,"request":null}}`。
4. 每次业务派发至多两批工具，同批参数须已知，每个调用分别计费。另有一次格式补正，最多四次模型调用。record 回调记录版本、耗时、token、补正及失败代码。跨派发的总账由宿主维护。密钥放在运行环境中，避免记录原文、具体住址和联系方式。内置字段过滤不能替代自由文本脱敏。
5. 测试替身仅在 tests 下。真实客户端缺失时显式标示离线模拟。Coordinator 可复用客户端，单独实现决策策略，不能把 Coordinator 传给 BusinessAgent。

## 6. 从证据到重算与重排

**一条引用对应一种对象**。message_id 关联信封，task_id 关联派发，call_id 关联工具调用，claim_refs 指旧判断，evidence_refs 指已登记证据，fee_refs 指费用项 fee_id。audit_ref 指规则核验记录，draft_ref 指本地草稿。不可用相同房号代替这些引用。每次返回后保留原始输入、回包、来源版本和时效，按证据号查询，禁止整体送入提示词。

### H03 延迟收到合同的验收路径

1. Scout 交付规格候选。按其 evidence_refs 从 `scout_tools.evidence` 取详情、在租和去重记录。别名只合并来源。缺证保留 PENDING。Scout 续派传入经授权的 scout_ids；同一游标只在原查询实例有效。
2. Analyst 首算 TRIP + COST。`first_tools.transit.fares[assessment["trip_ref"]]` 适用于本例的汇总通勤。月总 311200 分、签约 580000 分，basis 为 PROVISIONAL。登记旧费用判断及其编号，暂不入选。空 fee_refs 本身不能证明已无额外收费。
3. Auditor 的 claim_refs 传旧判断编号，多房源另传 `claim_listings={旧判断编号: 房源编号}`。第 7 条证据产生 R04，管理费 800 基点和宽带 12000 分/月，首月签约应付。核验通过也只表示风险维度 CLEAR。确认 request 的 REVISE、Analyst、房号、旧判断和新证据吻合。不要从 summary 提取数字。
4. 宿主调用 `review = audit_tools.fee_review_for(audit_result, key, expires_at=deadline)`。仅当前完整 CLEAR 可签发。新任务同会话、新 task_id，checks 只传 COST，listing_ids 只传受影响房源，fee_refs 取 `[f.fee_id for f in review.fees]`。payload.evidence_refs 合并审核来源和获准票价引用。调用第 3 节 dispatch 时传 `reviews=[review]` 和 `fares={trip_ref: first_tools.transit.fares[trip_ref]}`。
5. 按 cost_ref 读取 `tools.cost.evidence[cost_ref]["result"]["data"]` 取得完整账单。新月总 346400 分、签约 615200 分，超月预算 26400 分。保留原账单，链接旧判断、新判断和触发证据。版本未变时沿用通勤与规格；重复证据不重复累计。合同先到则首算直接使用审核。完整示例见 [联合测试 first_pass 与主场景](../../tests/test_business_loop.py)。
6. 调用 `rank_candidates(rows, constraints, session_id=session_id, constraint_version=version, now=clock())`。rows 中每条 RankingCandidate 取同版 listing、session_id、constraint_version、spec_eval、cost_eval、risk_eval、bill、review、commutes 或 trips、expires_at。三个 eval 均为带证据的 RankingClaim，状态取 VERIFIED、PENDING、REJECTED。bill 取完整工具数据，review 取 Auditor 的单房字典，不能传 FeeReview 对象或精简 assessment。cost_eval 的证据应含 cost_ref 和实际交通引用。详见 [RankingTests](../../tests/test_ranking.py)。
7. 读取 items、excluded、pending。首批五套仅 H05 合格，目标两套时将已处理房源放入 exclude_ids，在原授权范围补搜。补搜批次先核租约再完整算账。最终 H07、H05、H08 得分分别为 75.48、48.28、31.48。若首批已够或范围已尽，停止补搜。排名结果不代表可预约。

### 宿主提交前检查

- **派发前**　核对会话、授权、当前条件版本、任务时钟、证据期限和剩余额度。仅下发目标所需信息。运行时会检查单次工具额度，宿主还要按每次实际调用扣减全局预算，包括失败调用。
- **回包后**　校验 reply 归属、业务 Schema、引用对应的房源与版本、来源原文及有效期。模型建议不直接改状态。多房任务逐条处理，缺项不能填零。只改费用时不能用本轮空值覆盖有效出行数据。
- **写入前**　再读当前版本，拦截迟到回复和重复提交，事务内登记事件、证据、判断及依赖失效。记录发起原因和停止原因。草稿只在 ClauseTools.drafts 中，询问、正式预约、取消分别授权。

## 7. 推荐开发顺序与待联调项

| 顺序 | B 的交付 | 完成标志 |
|---|---|---|
| 1 | 应用层单次派发和可替换时钟 | 从自己的入口分别执行三个角色，能还原 TASK、工具记录、RESULT |
| 2 | 证据存储、版本校验和全局预算 | 重启可查历史，重复提交不重复计费，旧版本不能覆盖新判断 |
| 3 | 真实模型适配器 | 单角色真实调用可观测；核对超时、格式错误、越权及降级标识 |
| 4 | Coordinator 和调度 | 按[纠偏设计](../04-群聊调度与纠偏/README.md)复现合同先到和后到两个分支，能按需补搜，预算耗尽可停止 |
| 5 | 行程、预约、页面与部署 | [预约方案](../06-预约与行程/README.md)中的配置确认、回执未知查回执、拒约改期和已约站点保护通过 |
| 6 | A/B 联验 | 对照[验收方案](../09-测试实验与答辩/README.md)记录真实模型表现，区分业务准确率与调度效果 |

**已知限制**　H 系列原始快照缺 place_id，Scout 会暂停交付。联合测试的 located 只为副本补模拟地点号，不提供坐标。夜班样例和 H 系列汇总票价是独立版本，不能直接拼接。晚班续派仅传宿主重新授权的 route_ref 和 `previous=上次工具.transit`，跨会话、约束或路网变更须重查。租约规则仅覆盖教学表达，不能验证任意附件真实性。测试宿主不验证并发、数据库恢复、真实模型决策、地图服务、真实发送或预约。详见[审查记录](../09-测试实验与答辩/开发者A业务审查.md)。

排错时先保留脱敏的任务、角色版本、工具名、错误码及最小输入。业务工具或角色证据不符交 A；派发、存储、模型服务及页面交 B。公共字段变更先对照双方调用点和回归样例，避免在适配器里复制另一套协议。
