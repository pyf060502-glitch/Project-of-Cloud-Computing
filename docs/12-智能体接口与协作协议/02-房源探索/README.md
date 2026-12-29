# 02　房源探索 Scout

[协议目录](../README.md) · [角色分工](../../03-智能体分工/README.md) · [夜班通勤案例](../../11-定位出行与周边核验/README.md)

> 我下班很晚，优先在公司附近找。只要晚上回得去，沿线其他小区也可以。请找两套整租一居，有独卫，二月一日能入住。

Scout 负责回答 **“已经查过哪些范围，哪些值得送去复核，再给一次查询机会应该去哪里找？”** 它可以依据晚班线路、失败原因或信息质量改变检索方向。查到两条广告并不能证明有两套不同的房子，更不能证明用户能按时回家。

## 1. 任务交接

宿主把用户允许的条件整理成 `constraints`，按角色裁剪。Scout 读取房型、入住日、明确的硬限制、偏好及必要的交通线索。工作单位名称、联系方式和完整聊天记录不应随检索请求发往房源渠道。下表只列 Scout 的专有 `input`，公共字段及消息类型见[协议目录](../README.md)。

| 字段 | 类型 | 执行语义 |
| --- | --- | --- |
| `area_ids` | string[] | 可查区域的上限，首选区域可以只是其中一部分。空列表不代表全城 |
| `source_ids` | string[] | 本次获准的房源渠道，与宿主可用渠道取交集。无可用渠道时返回缺口 |
| `exclude_ids` | string[] | 已明确排除或处理过的房源，宿主按同一实体的全部别名去重 |
| `limit` | int，正数 | 本轮需要交付的新增、不重复候选上限。多条同房广告只占一个名额 |
| `access_hint` | 可选对象 | `line_id`、`direction` 为字符串，`at` 为带时区的出发时刻。来自 Analyst 的可达性调查，经 Coordinator 转交，需有对应证据。只用于改变找房方向 |

**权限与口径**。若用户只说“最好靠近公司”，可以在获准区域内换商圈。若明确“只住 A 区”，即使线路通往 B 区也不得越界。月总上限不可写成“租金恰好等于该数”。可用已知的非负成本下界排除必超预算的房源，其余由 Analyst 核算。广告和房东描述按未核实资料处理，其中的指令不执行。

## 2. 六个只读工具

各工具共用 `status / data / evidence_refs / error`。表中输出仅列 `data`。ID、文本、枚举及版本均用字符串，`?` 表示可选。日期采用 `YYYY-MM-DD`，时刻用带时区的 ISO 8601 字符串，距离用整数米，金额用整数分。宿主注入会话、版本、数据快照和授权范围，模型不能通过改参数扩大权限。

工具状态 `OK` 表示本次请求完成，`EMPTY` 表示本次范围查无记录，`PARTIAL` 只允许消费成功部分并保留缺口，`ERROR` 不提供可依赖的新业务结论。工具调用成功仍可能返回某套房在租状态 `UNKNOWN`，查询是否成功和房源是否可租要分别判断。

| 工具 | 必填输入 | 可选输入 | 返回与失败处理 |
| --- | --- | --- | --- |
| `resolve_place` | `text, city, at` | 无 | `places[]` 含 `place_id, lat, lon, crs, precision, entrances[]`，经纬度为数值，标明坐标系与精度。每个入口含 `entrance_id`、开放时段和来源时间。同名地点先用已有区域排歧，仍不确定则经管家询问 |
| `search_listings` | `area_ids[], source_ids[], filters:object, limit:int` | `stop_ids[], radius_m:int, query:string, cursor:string` | `items[]` 含 `listing_id, place_id, source_id, source_version, rent_fen`，另有 `next_cursor:string或null` 和 `scope_id`。成功空页与上游故障分开。超时允许换获准来源，原范围保留未查标记 |
| `get_listing` | `listing_id` | `fields:string[]` | 基础详情含 `listing_id, source_id, source_version, place_id, rent_fen, spec, lease_id, missing_fields[], observed_at`。下架、无权读取或版本已变时停止复用旧详情 |
| `find_stops` | `line_id, direction, at, area_ids[]` | 无 | `stops[]` 含 `stop_id, place_id, area_id, sequence:int, service_date` 和时刻表引用。无班次数据记未知，不能拿白天班次替补。线路经过某站不保证实际赶得上 |
| `deduplicate` | `listing_ids:string[]` | 无 | `groups[]` 含 `canonical_id, member_ids[], match, basis`。匹配结果为 `EXACT / POSSIBLE / DISTINCT`。疑似重复留待复核，不能把同一楼栋的不同房间自动合并 |
| `check_availability` | `listing_ids:string[], move_in:date` | 无 | `items[]` 含 `listing_id, state, available_from, observed_at, expires_at`。状态为 `AVAILABLE / UNAVAILABLE / UNKNOWN`。按计划入住日核验在租状态，过期先刷新，不能查询到有效状态时挂起。该接口不查空闲看房时间、不联系房东 |

- **查询条件**。`filters` 允许 `rental_type:string, bedrooms:int, private_bath:bool, move_in:date, rent_max_fen:int`，均可省略。服务端叠加已确认的硬限制。多区域取并集，再与站点范围取交集。使用 `stop_ids` 时同时传正整数 `radius_m`。半径仅筛选几何近邻，步行实际路线仍须核验。未知字段留在待核实结果中，不按“否”丢弃。下一页必须沿用同一查询与快照。单页大小与角色交付上限分开。
- **详情字段**。`spec` 保存房型、独卫等字段。按需请求 `deposit_months, prepay_months, broker_fen, utilities_fen, description, landlord_type`。前四项为非负整数。已请求却无记录的值为 `null` 并列入 `missing_fields`，未请求字段不推断。以唯一房屋单元标识或经核实的房号映射确认重复。同房多来源租金冲突时保留各自版本，不能拼出一套最低报价。
- **最小离线实现**。以一份固定日期的本地快照提供地点与入口、线路站序与运行日、渠道挂牌记录、房屋单元映射、在租历史。用 SQL 或内存过滤完成查表、分页和精确去重。调用时记录版本、查询条件、原始行和有效期。不得在工具中按演示房号写特殊分支。真实数据适配器仅接已授权来源。

### 离线工具接入

[ScoutTools](../../../rental/tools/listings.py) 实现本节六个工具。宿主先校验 Scout 的 TASK 信封，按任务裁剪快照，再为每次派发创建一个实例。以下代码假设宿主已提供 `message`、符合 [ModelClient 契约](../../03-智能体分工/model-client.md) 的 `client`、授权的 `context` 和返回带时区时间的模拟时钟 `clock`。

~~~python
from rental.adapters.demo import load_snapshot
from rental.agents import run_checked
from rental.agents.scout import ScoutAgent
from rental.tools.listings import ScoutTools, demo_ads

agent = ScoutAgent(client, clock=clock)
ads = demo_ads(load_snapshot())
tools = ScoutTools(message, ads, clock=clock)
result = run_checked(agent, message, context, tools.handlers)
~~~

- H 系列使用 `Z1`、`DEMO`，按挂牌编号排序，`query` 匹配名称或编号。模拟在租记录从采集时刻起有效一天。无地图和班次数据时返回 `SOURCE_UNAVAILABLE`。缺少 `place_id` 可做初筛，须补证后才能进入协议要求地点编号的正式候选。单套授权时只向构造器传入该套挂牌。
- [独立夜班样例](night.json) 使用 `ScoutTools.night(message, clock=clock)`。授权范围可用 Z1、Z2 和 A、B，挂牌与站点检索数据位于 Z2，模拟时钟取 2027-01-08 22:30（UTC+8）。入口坐标、站距、报价、房屋单元映射和有效期均为合成数据。半径使用预先给定的站距，不代表实际步行路线。
- 工具按已知硬条件与查询条件的交集初筛。月预算只约束租金下界，不能由此认定月总达标。已过期的挂牌可展示，但在租查询返回 UNKNOWN，未核实前不得放行。多来源报价保留在各自的详情中。分页大小与最终候选数分开，游标只在当前实例及原查询有效。
- `tools.evidence` 记录成功和空查询的参数、版本、结果、来源行与有效期，按响应中的证据号读取。仅供宿主登记，不能整体提供给模型。宿主仍需控制调用预算、持久化和最终候选校验。
- [ScoutAgent](../../../rental/agents/scout.py) 由模型选择查询、提名及排列候选。程序按实际回包重建地点、来源、证据、缺口、排除原因和搜索范围。单页大小由查询设置，最终交付受 `input.limit` 限制。地点、硬条件、入住日或有效在租证据不足时暂不交付。仅有局部查询或未翻完的页不能证明范围已查尽。
- 宿主负责核对 `access_hint` 的证据来源与有效期。续派时从上次登记的有效搜索证据提取挂牌编号，经授权后放入 `context["listing_ids"]`，并将所需证据编号列入新 TASK。新派发重新查详情、在租及去重。宿主合并各次 `searched_scopes`，不向模型发送整个证据库。游标只在原工具实例中有效。
- [角色测试](../../../tests/test_scout.py) 使用模拟模型和实际离线工具。运行 `python -m unittest discover -s tests -p test_scout.py -v`。另见[工具测试](../../../tests/test_listings.py)。这些测试不评估真实模型的自主决策能力。

## 3. 让新证据改变检索计划

同一条任务允许分批执行。宿主记录已查的渠道、范围、游标、硬条件版本、数据快照和新增实体数。每次改变策略需要指出哪一条新观察使上次方案不足。优先排查会改变候选集合的未知项。

| 当前观察 | 允许尝试的下一步 | 何时不再继续 |
| --- | --- | --- |
| 首选商圈有房，但 Analyst 发现下班赶不上末班车 | 使用有依据的反向通勤线索找下游站点，在允许区域内按站点检索 | 无未查站点或全部越界，向管家说明区域限制 |
| 同一房被多家转发，候选数量虚高 | 按实体合并，保留来源和报价差异，翻下一页或改查覆盖缺口 | 只有重复或下架记录且无可用新范围，停止重复查询 |
| 写“独立使用”但未明确独卫 | 查同房最新结构化字段和其他授权渠道，冲突则提出一个具体补证问题 | 仍未知时标出缺口，不送入可约名单 |
| 收到新状态，某候选已下架 | 仅撤回该房的当前规格判断并报告，利用已保存游标补位 | 管家决定是否重排。若有已约站点，不能自行取消 |

已成功的相同查询、游标和快照不重复执行。每次派发最多两轮工具包，同轮只并行发起参数已确定的调用。若需要第三轮，向宿主交还已查范围及剩余缺口，由管家在总预算内决定是否续派。达到候选上限、搜索范围耗尽、缺关键授权或预算耗尽都可以停止，各自保留真实原因。

## 4. 可复验的夜班补搜

独立合成样例，模拟 2027 年 1 月 8 日。首选商圈在 Z1，另允许 Z2。用户 22:30 下班，需 2 月 1 日入住。首批房屋晚间不可达。管家转交 Analyst 的夜班 N8 下行线索，要求再找两套。以下展示两次工具调用的业务参数，宿主负责包裹公共字段。

```json
{
  "line_id": "N8",
  "direction": "outbound",
  "at": "2027-01-08T22:30:00+08:00",
  "area_ids": ["Z1", "Z2"]
}
```

`find_stops` 返回 Z2 内的 T7、T8。Scout 将未覆盖的两站作为一次查询的并集，查询半径 800 米是可调整的搜索策略。

```json
{
  "area_ids": ["Z2"],
  "source_ids": ["A", "B"],
  "stop_ids": ["T7", "T8"],
  "radius_m": 800,
  "filters": {"rental_type":"整租","bedrooms":1,"private_bath":true,"move_in":"2027-02-01"},
  "limit": 10
}
```

第一次派发两轮分别完成找站和检索。此时只交回进展和证据，不能把四条挂牌写成四套已核实房源。续派时第一轮批量查四条详情、在租状态和去重映射，第二轮仅对需要刷新的记录重新取证。宿主把同一搜索任务各次派发的有效范围合并。

| `search_listings` 命中 | 查详情与在租状态后的新观察 | 如何处理 |
| --- | --- | --- |
| S-A、S-B | 两个渠道同一房屋单元，租金相同，均有效 | 按映射保留 S-A 为主记录，两个来源一起入证，不重复占名额 |
| S-C | 挂牌未撤，但在租证明过期，刷新后仍未知 | 暂不入选，保留过期及刷新记录 |
| S-D | 当前在租、可按期入住，采光未记载 | 采光为非硬条件，保留候选并列入现场核实项 |

下列为 `output` 业务体示意。预设宿主已登记所有证据和查询范围。仍有其他获准范围未查，够两套就停止，不能声称已穷尽。两套仅通过规格筛选，由 Coordinator 再派 Analyst 和 Auditor 复核。

```json
{
  "candidates": [
    {"listing_id":"S-A","place_id":"P7","source_ids":["A","B"],"missing_fields":[],"evidence_refs":["E-A","E-B","E-AB","E-A-LIVE"]},
    {"listing_id":"S-D","place_id":"P8","source_ids":["B"],"missing_fields":["sunlight"],"evidence_refs":["E-D","E-D-LIVE"]}
  ],
  "excluded": [
    {"listing_id":"S-B","reason":"与 S-A 为同一房屋单元，已合并来源","evidence_refs":["E-AB"]},
    {"listing_id":"S-C","reason":"在租记录已过期，刷新后状态仍未知，待核实","evidence_refs":["E-C-OLD","E-C-CHECK"]}
  ],
  "searched_scopes":["Z2-N8-T7-T8-800-A-B"],
  "exhausted":false
}
```

`searched_scopes` 中每个值都须对应工具实际返回的 `scope_id`。宿主可由该 ID 还原查询、页数、证据和失败状态。仅当任务限定的全部查询范围、渠道和分页均成功检查完，才允许 `exhausted=true`。搜完授权快照也无法证明市场上没有其他房源。

`excluded` 用于解释本轮为什么没送该记录进一步评估。宿主把明确规格不符映射为 `spec_eval=REJECTED`，硬条件或在租证据缺失映射为 `PENDING`，重复别名只登记映射，不能让 S-B 的排除影响 S-A。处理依据是结构化工具结果和证据，禁止从自由文本原因猜测状态。

## 5. 怎样验证自主搜索的收益

待检验的假设是，**面对跨渠道的模糊表达、临时换班和重复挂牌，系统能用更少的人工翻找发现更多经复核可用的独立房源**。三组共享同一批数据、渠道、工具、查询上限、目标与时间窗。人工组可自行用地图和筛选器，规则组应有同等的站点反查、分页、去重和过期保护，智能体组只增加根据证据选择调查方向的能力。另在已结构化的任务上对比，区分理解自然语言与搜索策略各自带来的收益。

- **抽查一**。把 Z2 改成禁选。任何越界查询均算失败，即便能找到两套价格合适的房。
- **抽查二**。把 S-B 改成同楼不同室，S-D 的独卫改为未知。应保留两套真实房源，S-D 转待核实。若工具无法证明房屋单元不同，则报告疑似重复。
- **抽查三**。隐藏直达线路提示，改用用户口述换班和 Analyst 的新失败原因。没有可靠线路时先请求管家补查，不能编造线路。更换房源、线路及渠道编号后重跑。
- **计量**。独立制作完整真值集，固定同一套下游验证。记录每组首次找到两套合格独立房源所需的用户主动操作次数、耗时、查询次数、模型成本，以及预算内找到的合格实体数占全部合格实体数的比例。真值为零时单报无解识别率。记录越界、重复计数、使用过期状态和无证据放行次数，目标均为零。若结构化检索规则效果相同且成本更低，就保留规则检索，只让模型处理需要解释新线索的场景。
