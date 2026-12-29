# 开发者 A 业务代码审查与联调基线

范围覆盖离线数据适配、公共契约、模型执行循环、三个业务角色、检索、通勤、费用、租约、排序及测试宿主。以 dev-a 的联合验收提交 `1d3697a` 为修复前基线。未改动 Coordinator、调度、数据库、预约或真实模型客户端。

## 复现与修复

| 检查点 | 发现及处理 | 验证位置 |
| --- | --- | --- |
| 风险误放 | 同段末尾的“不得转租”曾屏蔽前句的无授权事实。只去除限制再次转租的短语，保留当前出租依据 | test_clauses.py |
| 推荐误放 | 将 H07 月总改为 1 分而保留原明细，原排序仍可入选。现在复核基础项、两份合计、费用引用和类型，矛盾时转待核实 | test_ranking.py |
| 接口异常 | 账单 assumptions 或费用编号列表为 null 时排序可能抛异常，现按不完整数据处理 | test_ranking.py |
| 费用去重 | 同项同价的不同编号只收费一次，原先第二个编号丢失导致排序认为未核全。现在 included_fee_ids 同时覆盖已在基础价或其他记录计入的项目 | test_cost.py |
| 营业时间 | 重叠营业区间曾按第一段提前判关门。现检查连续覆盖整个停留期，跨空档仍不可用 | test_transit.py |
| 模型请求 | 第二轮 task.budget_left 与 calls_left 曾不一致。现在同步剩余次数并保留原任务，补充嵌套敏感字段过滤 | test_agent_runtime.py |
| 重复实现 | 数据适配层统一教学目的地别名及早高峰代码。费用和排序共用 base_items，不在排序中独立定义押付公式 | 费用、通勤、排序及闭环测试 |

未发现生产模块按 H03、H07 等验收房号选择答案。demo-v1 的房型、可入住日、工作日早高峰和租约规则属于教学假设。换数据源时必须核对这些前提。

## B 接入时的边界

- 使用 `run_checked`，同一派发绑定同一个 TASK、时钟和工具实例。按角色分别提供 ScoutTools、AnalystTools、ClauseTools。后两者可用 tools.context。多房复核另提供 claim_listings。每个角色按派发上限执行，全局预算和重放去重归宿主。
- H 系列缺少 place_id，标准 Scout 会暂停交付。联合测试仅在副本设置模拟地点编号，不提供真实坐标。分段路网与 H 系列汇总票价不可跨版本混算。
- 传给 RankingCandidate.bill 的是按 cost_ref 查回的完整费用工具 data，不能直接使用 Analyst 的精简 assessment。排序检查结构和金额一致性，不能证明记录来自可信工具。宿主仍需检查来源、归属、有效期和版本。
- 费用审核使用 ClauseTools.fee_review_for。即便无额外收费也要有明确审核。合同文本规则只覆盖已测试的教学表达。自由文本须在进入模型前脱敏，字段过滤不能识别任意原文中的个人信息。
- 测试宿主以 scripted mock 选择动作。未验证真实模型自主性、远程超时、持久化恢复、并发重复派发或正式调度。宿主与适配器完成后另验。

## 本地复验

在仓库根目录的项目虚拟环境中执行。

~~~powershell
python -X utf8 -m rental
python -X utf8 -m unittest discover -s tests -p test_business_loop.py -v
python -X utf8 -m unittest discover -s tests -v
python -X utf8 -B "docs/12-智能体接口与协作协议/06-联调样例/verify_examples.py"
git diff --check
~~~

本轮全量 138 项通过，包含 6 项联合测试。延迟提供合同后，H03 月总从 3112 元修正为 3464 元。补搜后合格名单按顺序为 H07、H05、H08。重新编号、去掉附加费、合同先到、重复核算、无剩余房源和原始地点缺失均有对照。
