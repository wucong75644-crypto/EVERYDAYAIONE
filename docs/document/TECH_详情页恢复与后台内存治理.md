# 详情页恢复与后台内存治理

适用于基于 `aaf8d7d3` 的隔离候选及其 [403](../../backend/migrations/403_detail_execution_guard.sql)、[404](../../backend/migrations/404_detail_runtime_summary.sql) 迁移。生产状态须另行核实。[线上止损预案](../runbooks/detail-execution-containment.md) 待批准。

## 故障与责任

旧版在失败后重新开窗，当前窗口的预约次数和截止时间随之重新计算。媒体预检早于模型预约，预检失败可不消耗模型额度。旧工作进程还可凭早先的 planning 快照认领已经失败的组。窗口和阶段数组增长后，按项目读取完整计划、逐组再汇总会反复解码同一批历史。单笔处理量和服务整体内存占比须分别测量，历史行数无法证明供应商受理次数。

公共调度器负责候选公平性、容量与资源压力。详情页服务解释运行批次、分组、阶段、位置与有效进展。数据库在事务中校验归属、状态、版本、租约、预算与操作身份。模型仍在原授权内选择合法方法和参数。原供应商回执与积分账本继续分别证明受理和结算。其他业务不会自动继承详情页的阈值或恢复状态。

## 计划组的执行资格

1. [扫描与汇总](../../backend/services/detail_page_generation.py) 只发现当前运行批次的轻量候选。持有候选不代表已获执行权。详情页认领走 `claim_ecom_image_plan`，按项目、根计划和计划的锁顺序重新确认当前组、主体和租约。只有 planning 可以取得新租约，failed 须经过合法恢复。成功认领在媒体预检之前计数，同一组连续 3 次认领未取得有效进展后拒绝继续自动认领。有效进展依据阶段推进及第三阶段持久化的有效位置草稿。扫描、写入更新时间和重开窗口均不算进展。
2. [自动恢复](../../backend/services/detail_page_recovery.py) 使用原 `delivery_recovery`，按计划、受理和具体图片位置分别核验来源。每个恢复键累计最多 5 次，连续无进展 3 次或达到截止时间可提前阻断。首次规划失败记录 60 分钟截止时间，其他恢复键用自己的截止时间。旧记录缺时钟且有恢复历史时保守参考创建时间。退避上限 300 秒，恢复认领租约最长 60 秒且受截止时间约束。重复等待不增加次数，旧来源不能重新打开同源 blocked。规划超限转 manual，其他键可单独 blocked。单项失败不撤销已完成的兄弟组。
3. `reserve_ecom_plan_attempt` 再查租约、执行代次和期限。原单窗口按阶段或位置的 3 次限制保留，跨窗口同计数键基础上限为 5，人工授权另计。当前和历史窗口中的 started、uncertain 需要核对原操作，本地关闭流不证明供应商未受理。保留阶段和位置原有并发依赖，禁止重开窗口绕过未决执行。
4. 进入 ready 后，原图复核前由 `claim_detail_acceptance` 取得 `acceptance_guard`。未受理时的自动认领达到 3 次或截止即转人工。首单受理租约最长 120 秒，不能超过该批预算期限。人工恢复后仅允许本代一次受理认领。租约和代次在 `accept_claimed_detail_group` 受理或写入错误时复核。旧令牌不得覆盖新结果，已具备全部位置任务时直接回放。
5. 模型预约事务提交和图片任务插入事务提交分别界定在途工作。暂停后已获许可的原操作仍可能实际发出并产生费用。保留在途租约和原单回执路径，汇总遇有效规划租约仍维持 analyzing。暂停前开始的预检不授权暂停后取得新预约。结果不明须先对账，禁止通过新请求编号重发。图片任务插入另受 `guard_detail_new_order` 校验，原单更新、结果保存及确认或退回积分沿用原逻辑。
6. [组控制与历史](../API_REFERENCE.md#主图详情页草稿) 只允许当前主体在对应项目和批次下操作。控制状态 `execution_guard.state` 与原计划状态分开。active 表示仍可接受准入检查，paused 暂停新增执行，manual 等待人工，terminated 终止本组后续工作。每次有效控制推进 epoch 并写入受行级策略保护的 `detail_execution_controls`。同一操作重放返回原回执，刷新计划确认最新状态。恢复原组时检查未知预约，保留历史和累计次数，新增一次规划租约机会及 60 分钟人工时限。终止不能在同组撤销，重新开始新一轮仍受当前项目、原租约、未决执行及在途任务限制。

## 内存与历史

- [分组维护](../../backend/services/detail_page_maintenance.py) 在同一轮并发维护间共享按位置选出的最新图片任务，最后仍活跃的维护任务结束时再锁定项目，读取当前批次汇总。已齐备的成功组跳过再次受理，暂停组保留必要的汇总。跨进程仍须数据库校验，不能推定整机仅运行一次查询。
- [任务列表](../../backend/services/detail_project_tasks.py) 与详情页读取 `detail_runtime_summary`。404 触发器在相关输入变更时重算摘要。旧行摘要为空时查询在数据库内计算兼容值。旧行解压、校验未知预约、历史分页及原有结算仍有数据库开销。保留 `stage_attempts` 原顺序和 `previous_windows`，不截断、不按最后几条求和。阶段数组长度仍参与恢复来源判断，有效阶段和命中的位置草稿仍参与计费。
- [通用轮询](../../backend/services/background_task_worker.py) 和超时清理按任务 ID 游标分批选取所需列。轮询按并发限额分批创建协程。页大小限制行数，单行较大的请求或待保存正文仍需测量。
- [公平调度](../../backend/services/background_jobs.py) 仅对已接入的详情规划和维护池申请[主机槽位](../../backend/services/background_admission.py)。同服务用户、同临时目录、同池名的本机进程共享文件锁。两个池分别计数，进程退出释放锁。分机、隔离临时目录或其他未接入任务池不受该共享上限约束。
- Linux 参考主机可用内存及可读的本组 cgroup v2 余量，取较低比例。低于 20% 时暂停两池新增准入，20% 至不足 30% 时降至配置容量的一半并至少保留一个槽位。降档后至少 15 秒才可提高限额。已有任务不被强杀，独立原单查询和结算路径保留。关注 `background_capacity` 与 `background_slot_unavailable`，核对实际服务是否共享锁目录。非 Linux 仅执行槽位限制。此处不修改机器规格、Swap 或系统服务硬上限。

## 验证与放行

| 核验路径 | 独立检查依据 |
| --- | --- |
| 旧快照、预检、跨窗口与未知单 | [独立差分用例](../../backend/tests/test_detail_governance_independent.py) 在同一隔离库先复现旧行为，再装 403、404 验证阻断和有效进展 |
| 并发、控制和账务 | [控制测试](../../backend/tests/test_detail_guard_postgres.py) 及独立用例核实双进程认领、暂停事务提交和回滚、迟到回执、两种规划结算、图片成功确认和失败退款 |
| 历史及读放大 | [摘要测试](../../backend/tests/test_detail_runtime_summary.py) 核对顺序、来源、可见范围。[大样本对照](../../backend/tests/test_detail_projection_memory.py) 设置 `DETAIL_MEMORY_BENCH=1`，同一对计划比较完整记录和摘要的 Python 分配峰值 |
| 资源压力 | [准入测试](../../backend/tests/test_background_admission.py) 核验容量降档、进程退出释放、按游标翻页。另需模拟目标 Linux 负载观察长期 RSS、PSS、前台延迟与结算积压 |
| 页面 | [控制组件](../../frontend/src/components/detail-page/DetailExecutionControls.tsx) 与[交互测试](../../frontend/src/components/detail-page/__tests__/DetailExecutionControls.test.tsx) 核对确认、取消、结果未知和历史翻页。真实页面需另验操作后刷新及持久化读回 |

上述为取证入口。单次合成对照只说明查询解码差异。长期压力、真实供应商成本和线上 OOM 归因须单列证据，不能用单测覆盖。切换顺序、旧行回填及回退见[止损预案](../runbooks/detail-execution-containment.md)。
