# 17　统一工作循环、任务权限与独立审核

[代码文件树](../../README.md#代码文件树) · [原始建设清单](../15-任务授权与独立审核/README.md) · [工作流联调测试](../../tests/test_workflow.py)

## 用户原话怎样交给管家

正式入口是 `work`。创建会话时，`create_workflow` 保留第一句话，将带 `role=user`、原始正文和消息编号的事件送入管家的收件箱。首轮管家收到 `goal`、`messages`、本轮事件、可用工具和空的 `constraints`。尚未确定的条件保持缺省，管家可以先查状态、建计划、追问、直接提出结构化条件或委派已经满足前置条件的调查。其他角色按任务接收必要字段，不自动获得完整对话。

~~~powershell
$db = "work.sqlite3"
$goal = "我准备去北京实习，想找一个住得舒服一点的地方，平时可能经常加班，帮我看看。"
$r = python -X utf8 -m rental work $goal --db $db --json | ConvertFrom-Json
$r.questions
$q = @($r.questions.PSObject.Properties.Name)[0]
$r = python -X utf8 -m rental work --db $db --resume $r.session_id --answer $q "中关村，月总预算3200元" --json | ConvertFrom-Json
$r.constraints
$r.questions
$q = @($r.questions.PSObject.Properties.Name)[0]
$r = python -X utf8 -m rental work --db $db --resume $r.session_id --answer $q "通勤45分钟，签约最多1万元，找两套，2027-02-01入住，每月通勤22天" --json | ConvertFrom-Json
$r.messages
$r.recommendations | Select-Object listing_id, monthly_fen, commute_min
$r.limitations
~~~

上述每条命令都在新进程中运行。离线管家先问工作地和月总预算，再追问缺失的日期、天数与上限。原始目标始终保留。最后按可核验条件得到 H07 和 H05。工作日早高峰数据无法证明夜间交通可达，也没有核实主观舒适度。没有指定套数时展示所有已核验的合格候选。只指定 `--focus` 时在该房源范围内核验。

### 两条独立的条件录入路径

| 管家操作 | 宿主行为 |
|---|---|
| `parse_query(message_id)` | 可选的只读工具。根据当前会话中指定的用户消息返回 `fields` 候选。未识别的要求会反馈给管家，不会阻止创建会话 |
| `update_requirements(message_id, fields)` | 直接核对管家提议的字段。可以完全跳过解析工具。核对数值、单位、来源、权限和冲突后，合并新条件，不允许用管家自己发出的问题充当用户的回答 |

例如用户回复“我在望京实习”，离线管家可直接提交该消息编号和 `{"destination":"望京"}`。对于多项混合需求，离线策略可先调用解析工具。脚本模型测试也覆盖先查状态、再查条件的路径。两种操作都在管家可见的控制工具集中。

支持的字段包括工作地 `destination`、月总 `monthly` 和签约 `upfront` 上限（元）、单程通勤 `commute`（分钟）、`count`（套）、`move_in`（YYYY-MM-DD）和 `days_per_month`（天）。金额经校验后转为分。明确写“签约不限”等才记录为无上限。月租不能替代包含水电和交通的月总。

每次成功补齐条件递增 `requirements_revision`，`sources` 记录字段的用户消息编号。它与任务授权版本、计划修订号分开。已确认值冲突时保留原值并反馈原因。活动任务、待审授权、未结质疑或已提交的最终结果不能被新条件悄悄改写。若要改动已确认的硬条件，当前版本需新建委托。

| 业务动作 | 执行时需要的信息 |
|---|---|
| 查计划、查任务、提问 | 无须先提供预算和工作地 |
| 核验在租 | 入住日期 |
| 查询通勤 | 工作地 |
| 核费 | 已核实票价、工作地、月总口径、每月通勤天数 |
| 排名、宣布无解、推荐 | 含签约和通勤上限在内的完整条件，以及对应原件和独立复核 |

不带用户原话的新会话使用明确标记为 `demo` 的完整样例，初始文本包括入住日和通勤天数。恢复已有会话不会把演示文本塞入对话，也不重新调用解析器。升级前的旧归档只保留当时的结构化条件，原话无法追溯。

## 先跑三个案例

在仓库根目录、已安装依赖的 Python 环境中运行。默认使用离线决策和教学数据。

| 命令 | 可以观察什么 |
|---|---|
| `python -X utf8 -m rental work --focus H07` | 只查一套。管家直接委派，计划版本始终为 0，通勤 28 分钟，月总 2892 元 |
| `python -X utf8 -m rental work` | 搜索后建立计划，合同发现必付费后修改计划。独立审核通过后推荐 H07 和 H05 |
| `python -X utf8 -m rental work --focus H03 --withhold-cost --db work.sqlite3` | 故意少给一次核费权限。40 分钟通勤已保存，Auditor 判断有核费必要，程序等用户决定 |

需要逐项查看时加 `--json`。重点看 `trace` 中谁调用了哪个控制工具、`business_calls` 中实际执行了哪些业务查询、`permissions` 中还有哪些申请、`reviews` 中每项判断的版本和依据、`facts` 中哪些项目仍缺证。所有金额的内部单位为分。

## 审批与重启示例

以下 PowerShell 示例使用一个独立的本地文件。每次运行第一行查询都会新建会话。

~~~powershell
$db = "work.sqlite3"
$r = python -X utf8 -m rental work --focus H03 --withhold-cost --db $db --json | ConvertFrom-Json
$p = $r.permissions[0]
$p | Select-Object role, capability, objects, fields, uses, reason, review_reason, expires_at
$r.facts.H03
~~~

阅读申请，确认对象、理由、有效期和次数。若同意，只在该会话执行一次下面的批准命令。拒绝时把 `--approve` 换成 `--deny`。不同会话的编号不能混用。

~~~powershell
python -X utf8 -m rental work --db $db --resume $r.session_id --approve $p.request_id $p.version $p.scope_id
~~~

先前的命令行进程已经退出。恢复时从 SQLite 读取用户条件、工具原件、未完成任务、范围和审核意见。批准后沿用通勤票价，月总 3464 元、签约支出 6152 元。该房超出默认 3200 元月总上限，最终没有推荐。拒绝不会产生账单。两种情况都可用 `--resume $r.session_id` 单独查看，已完成的查询不再执行。普通提问通过 `--answer 问题编号 "回复文本"` 恢复，文本回复没有批准权限的效果。

授权以本机当前用户为信任边界。追加申请默认最多等待五分钟，会话有效期一小时，截止后在下一次调用时检查。命令行没有后台驻留进程。命令行默认使用当前目录的 `work.sqlite3`。使用自定义 `--db` 时请在恢复时指定同一个文件。文件保存用户原话和会话明细，请勿提交或放入真实个人信息。启用 `--live` 会把管家可见的对话发送给所配置的模型服务。

## 谁负责做决定

| 角色 | 能提出哪些动作 | 由宿主执行的限制 |
|---|---|---|
| 管家 | 查进度、记忆、证据、角色能力和排名，写或改计划，委派、追问、请求核查、提议交付 | 只能在可委派范围内安排业务工作，不能取消独立审查或改写排名 |
| Scout | 在授权教学范围内选择检索批量，核验房源 | 检索、去重、在租与详情核验封装在 `verify_listings`。只查指定房源时在构造检索工具前缩小数据源 |
| Analyst | 分批查通勤、复用有效票价、核费、申请缺少的能力 | 票价、必付费和账单必须有工具依据。缺通勤不能核费，缺合同不能把暂算当复算 |
| Auditor | 受托核租约，另有独立身份读取事件和证据、查通勤、提交质疑、审核增权 | 审核任务由宿主签发，预留单独额度。不能自批、改计划、代替用户同意 |

**角色指令与临时任务分开。** [work_policy.py](../../rental/orchestration/work_policy.py) 定义四份常驻指令和离线策略。管家通过 `delegate_task` 提供目标、房号、检查项、初始能力和完成条件。宿主绑定身份与上下文，拒绝伪造权限和越界参数。租约核查用 `request_review` 发起，管家无权为独立监督任务分配或撤回权限。

## 一轮工作怎样运行

1. [AgentLoop](../../rental/orchestration/agent_loop.py) 从 SQLite 取一个可运行的收件事件。一次 `step()` 最多请求一次模型。`run()` 在无可运行事件时返回。没有收件事件的角色不轮询。
2. [Workflow](../../rental/orchestration/workflow.py) 重新组装角色指令、任务、授权范围、事实、事件与工具参数。每个角色独立收件。控制工具用[参数定义](../../rental/orchestration/capabilities.py)校验。计划可选，计划文字不能直接触发调用。
3. 模型提出工具批次、等待或交付。批次按调用编号执行，同一事件内重播相同调用不会重复扣费。改变参数必须使用新的编号。切换任务或进入等待的控制操作放在批次末尾。
4. [PermissionManager](../../rental/orchestration/permissions.py) 检查角色、会话、任务、版本、对象、字段、用途、时限和额度。授权不足时可换方法或申请。Auditor 可以要求补材料、缩小、拒绝。确需增授才显示用户审批卡。Auditor 本人的增权由本地用户独立复核。
5. [业务适配器](../../rental/orchestration/work_tools.py) 使用原有 v1.0 工具和 [Dispatcher](../../rental/orchestration/dispatch.py) 验证原件。成功调用写入会话，失败调用回滚并返回错误。已耗尽的一次性授权允许查看刚取得的结果，不能再次执行。过期或已撤回的授权不再允许读取该调用的回包。
6. [ReviewLedger](../../rental/orchestration/review.py) 汇总观察事件。淘汰、矛盾和失败及时投递，计划变化、费用变化和完成摘要按批投递。权限申请有独立的审批记录。宣布无解、最终推荐、放宽条件、行程和对外动作需强制复核。最后由宿主重新核对硬条件、未解决问题和证据版本。

### 为什么审核和管家平级

管家不能指定哪些反例让 Auditor 看到。测试让管家因“直线距离 16 公里”淘汰 H01。宿主独立投递，Auditor 查到中关村工作日通勤 35 分钟，满足 45 分钟限制，于是提交 `REVIEW`。管家引用新证据撤回淘汰，重审版本 2 后才继续。H01 签约支出 11400 元仍超过预算，最终无法入选。16 公里来自脚本模拟的错误理由，35 分钟来自教学通勤记录，整个案例没有调用在线地图。

`PASS` 通过该版判断，`WARNING` 记录提醒，`REVIEW` 要求补证，`BLOCK` 阻止对应操作。必须引用新依据才能重新送审。重复意见不重复发起任务。未完成审查、预算耗尽、仍有等待时，均不把推荐发布为成功。

## 目前的范围

- 默认四个固定角色，单进程、本地用户、SQLite 单会话。可恢复批次边界之前已经提交的工作。没有做多用户身份认证、动态创建角色或多机并发执行。
- 默认策略走 `offline_decision`。指定 `--live` 才用已配置的模型服务生成动作。已有模型接入见[第 14 章](../14-Harness运行与评价/README.md)。离线和脚本模型的通过结果不能证明真实模型决策质量。
- 统一工作流现接入挂牌、租约、工作日通勤汇总和费用工具。分段交通、周边配套、实时房源及网页预约尚未贯通。对外联系、放宽条件和行程只能生成草案。审核不会发送消息、自动更改条件或提交预约。
- [用户原话和条件合并](../../tests/test_intake.py)、[工作循环](../../tests/test_agent_loop.py)、[任务权限](../../tests/test_permissions.py)、[独立审查](../../tests/test_review.py)与[完整工作流](../../tests/test_workflow.py)均有离线测试。运行 `python -X utf8 -B -m unittest discover -s tests -v` 同时检查 README 代码树。

## 本轮离线验证记录

- 全量 `unittest` 通过 255 项，其中 14 项覆盖用户入口和条件更新，16 项覆盖四角色工作流。
- 在测试中禁止调用 `parse_query`，脚本管家仍能依据两条用户消息直接提交条件并完成推荐。另一路先调用 `inspect_state`，再决定查询候选条件，查询本身不改状态。
- 用三个独立的 PowerShell 命令运行本章多轮示例，恢复后一共保留五条消息。H07 月总 2892 元、通勤 28 分钟，H05 月总 3012 元、通勤 38 分钟。核验范围只到教学早高峰。
- 现有 v1.0 协议样例校验通过。`evaluation.harness` 通过 8 个场景，`evaluation.compare` 通过 6 个脚本对照。没有发送远程模型请求。

## 接口变更边界

原有 `find` 入口用 v1.0 消息派发，管家读取并提交计划，三个角色按角色白名单执行，报告可归档。新 `work` 入口使用同一套教学数据、业务校验与排序，增加本地控制协议、可恢复的角色收件箱和审核任务。计划可选。两套入口不共享进行中的任务或授权。v1.0 公共工具和消息 Schema 保持不变。

受影响方为应用入口、CLI、管家、派发器和本地 SQLite 会话。新增的 `work_sessions`、`agent_sessions`、`agent_inbox`、`permission_state`、`permission_events` 和 `review_decisions` 与原有报告分开。控制动作只在宿主解释，不能作为 v1.0 业务调用发送。
