# 定时任务可靠投递

## 目标

定时任务执行成功不能以 Redis 发布成功或 WS 当时在线作为判断条件。执行结果、
推送目标和待投递状态必须先成为数据库事实。企微恢复连接后仅补送有依据的项目。

## 运行链路

`ScheduledTaskExecutor` 在 `complete_scheduled_task_success` RPC 内同时：

1. 完成 `scheduled_task_runs` 和任务下次调度状态；
2. 冻结各目标与结果内容，写入 `scheduled_task_deliveries`；
3. 把运行记录置为 `queued`，而不是伪称 `pushed`。

## 分目标核对

[定时投递](../../backend/services/scheduler/delivery_worker.py)和[会话投递](../../backend/services/wecom/delivery_worker.py)沿用各自原单。[发送证据](../../backend/services/wecom/delivery_evidence.py)按投递编号、冻结目标、来源版本和发送项清单核对。补送只处理原目标的缺项，不重跑生成、审批或扣费。

- 网页在同一事务中[核验投递资格](../../backend/services/wecom/delivery_scope.py)并保存消息。核对有效租约、组织、任务所有者和接收人的当前资格，以及原会话、当前任务配置和已有运行快照。每条在线通知发送前分别复查资格与已保存内容。网页保存不证明已读。
- 企微在有效租约内先预占单项，再用同一预占凭据写回。机器人主动发送按原连接和唯一请求号核对回复，应用消息按渠道响应核对。已受理项跳过。明确可重试的失败按原队列退避。拒绝、发送后超时、回包不明或预占后失联均停止自动补送。旧投递已有尝试却无充分证据时也须先核查原单。剩余项停下不会抹去已经受理的项目。
- [企微流式回复](../../backend/services/wecom/delivery_sender.py)先主动发送独立媒体项，最后处理正文。仍有效的流复用先前分片和保活共用的请求号，无法单独证明终帧受理，发出后按未知停发。流过期后正文仍排在最后，改走主动发送。

[运行历史入口](../../backend/api/routes/scheduled_tasks.py)先核用户、组织及成员有效性和 `task.view` 权限。其他有权查看者只见投递汇总。[分目标记录](../../backend/services/scheduler/delivery_history.py)仅向任务所有者投影本组织该次运行的结果投递，按 `deliveries` 分目标提供 `channel`、`state` 和可核验的 `accepted_count`、`item_count`，不返回企微目标凭据。网页 `saved` 依据原消息，`result_message_id` 还须指回本人目标。企微 `accepted` 只说明渠道受理，部分受理保留计数，送达和已读均未知。原证据为 `retryable` 但投递已进入 `dead` 时，显示 `stopped`（已停止自动重试），保留已受理计数。旧记录缺证时保留排队或未知状态，不能仅凭汇总 `push_status` 推断成功。见[历史展示](../../frontend/src/components/scheduled-tasks/TaskRunHistory.tsx)。

## 并发与兼容

- 周期扫描继续使用 `claim_due_tasks`。
- “立即执行”通过 `claim_scheduled_task_now` 原子领取，和扫描器互斥。
- 手动执行暂停或异常任务后，成功和失败都会恢复原有暂停/异常调度状态。
- [恢复调度](../../backend/services/scheduler/task_submission.py)按原计划计算下一次运行。周期任务沿用原表达式和时区，一次性任务要求带时区且仍在未来的 `run_at`。过期时需修改时间，或由用户另选立即运行一次。恢复不会自动补跑。
- [恢复预检与提交](../../backend/services/scheduler/scheduled_task_change_adapter.py)沿用原授权流程。预检只读，提交时重新检查操作权限。任务版本缺失或无效时拒绝提交。若当前版本与原版本不同，通过原操作授权后仅由原数据库过程回放已绑定的回执或返回冲突，不重新应用恢复操作。查询原变更单仍须通过既有读取权限检查。结果未知时只核对原单，不重发请求。
- 恢复预检和同版本提交分别读取当前组织中该任务的实际推送目标。网页收件人是当前操作者本人，或企微收件账号在本组织仍映射到操作者本人时，免查向他人推送的权限。其他目标均须核验操作者对该任务的 `task.push_to_others` 权限。
- 预检和同版本提交都检查执行策略、Skill 和执行范围，再校验冻结的调度。一次性任务恢复时间必须与原时刻一致。恢复提交先在同一事务内按顺序锁定变更单、已有回执和目标任务，按组织保护操作者和执行所有者的当前主任职记录，再复核权限和时间。锁超时返回冲突，禁止跳过复核。权限和 Skill 读取仍使用原访问范围，不代表冻结了全部外部授权来源。
- Redis 直推仍服务其他历史 best-effort 通道，但定时任务结果和失败告警不再经过它。

## 纯文字定时任务

只交付一份文字答复且无需取数时，[定时规划](../../backend/services/scheduler/scheduled_task_workflow.py)允许每步显式写 `tools: []`。候选、授权及必用工具均须明确为空，交付目标须通过[文字契约校验](../../backend/services/scheduler/scheduled_evidence.py)，并与批准计划的证据摘要一致。缺字段、混合步骤、依赖模板或条件采集的任务不能沿用此路径。

审批仍走原变更单，创建风险标记和已有非空授权保持原规则。预检、恢复时仍检查身份和权限。执行时不准备模板、历史目录或暂存区，Skill 不能扩大空授权，模型额外请求工具也不派发。模型须给出非空最终答复，仍按原完成检查和投递流程处理。见[零工具与拒绝用例](../../backend/tests/test_scheduled_text_only.py)。

## 删除与只读历史

只想暂时停跑时请用“暂停”。确认删除后，任务从常用列表移除，不能恢复、编辑或手动执行。打开定时任务面板的[已删除](../../frontend/src/components/scheduled-tasks/ArchivedTaskList.tsx)，展开任务可看最近 20 次执行摘要。已发出的通知无法撤回。同名新任务使用独立编号，历史按原编号查询。

### 删除怎样生效

1. 网页面板和聊天沿用[定时任务变更单](../../backend/services/scheduler/scheduled_task_change_adapter.py)。兼容接口 `DELETE /api/scheduled-tasks/{task_id}` 也返回变更单。收到提案只说明请求已受理，等变更单为 `applied` 再刷新列表。响应中断时先核对原单。
2. 删除须由有权操作的用户确认。提交时锁定原变更单、已有回执与任务，复核当前组织身份、`task.delete` 和任务版本。任务运行中、投递处于 `pending` 或 `delivering`、投递证据仍为 `reserved` 时均不归档。先核对原执行和投递状态，结果未知时禁止重发。
3. [迁移 416](../../backend/migrations/416_scheduled_task_archive.sql)接续 414，在原提交函数中记录 `archived_at` 和 `archived_change_id`，递增版本，置为暂停并关闭调度，清空下次运行时间和重试配置版本。数据库限制归档后更新及新增待投递。原回执保留 `outcome=deleted`，新增 `retention=archived` 和归档时间。单看暂停状态不能判断已删除。

新删除单须带整数 `diff.archive_contract_version=1`。缺少该标记或版本不符的旧待确认单不能直接确认。选择“保留任务”取消旧单，再从任务列表重新申请并确认。提交时，已有匹配回执只读回放原结果，不重复执行。没有匹配回执的旧单拒绝执行。

### 按当前权限读取

[任务接口](../../backend/api/routes/scheduled_tasks.py)核对当前组织和有效身份，按 `task.view` 限定范围。拥有删除权限不会扩大查看范围。

返回非空活动任务列表、任务详情、运行正文或归档运行摘要前，接口再次核实活跃身份和 `task.view`，按当前组织复查任务属主、版本及归档状态。身份或权限失效返回 403。任务消失、可见范围缩小或复查字段变化时返回 409，请刷新后重新查看。

| 读取 | 归档后可见内容 |
|---|---|
| `GET /api/scheduled-tasks?archived=true` | 在所选范围内按删除时间倒序返回编号、名称、删除时间、执行次数和上次执行时间。默认列表排除已归档任务 |
| `GET /api/scheduled-tasks/{task_id}/runs` | 默认 20 条，最多 100 条。返回任务与运行编号、时间、状态、耗时、积分、推送状态及删除时间。仅原任务属主可见[投递明细](../../backend/services/scheduler/delivery_history.py)。归档摘要不返回结果正文、配置或附件 |

任务、运行、投递、事件、草稿和预检沿用原关联，不另存正文副本。此规则只适用于任务管理中的删除，不恢复已物理删除的数据，不改变既有保留期限或账号注销规则。[企微账号合并](../../backend/services/wecom_account_merge.py)发现待移除账号仍有关联任务、归档或草稿时停止自动合并，由管理员核实。

### 升级与恢复边界

切换前停稳旧写入、调度和投递进程，核对提交函数定义、所有者及权限，漂移时停止。旧任务归档字段为空。仅当没有归档任务且没有归档回执时，才可按[416 逆向脚本](../../backend/migrations/rollback/416_scheduled_task_archive_rollback.sql)恢复到 414 的函数定义。已有任一记录时保留归档约束和兼容程序，暂停新增删除并向前修复。禁止清空证据或直接回退到可硬删的版本。隔离库验证见[历史留存、并发投递与回退用例](../../backend/tests/test_scheduled_archive_postgres.py)。

## 恢复时刻的最后校验

[迁移 414](../../backend/migrations/414_scheduled_resume_deadline.sql)在 410 的 `public.commit_scheduled_task_changeset(uuid,uuid,uuid,uuid,text,bigint,jsonb,text)` 原签名内修改恢复分支，不新增表或授权。已有幂等回执按原绑定回放。实际更新前由数据库用 `clock_timestamp()` 检查下一次运行时间仍有限且在未来，否则返回 `resume_time_invalid` 冲突，不能顺延或补跑。锁后再次核实当前权限；权限变化须拒绝，不能用预检成功代替提交授权。

受控发布时同时校验函数定义摘要、对象标识（OID）、所有者和执行权限，发生漂移应停止。仅在尚未应用 416 或已安全撤回 416 后，才按[414 逆向脚本](../../backend/migrations/rollback/414_scheduled_resume_deadline_rollback.sql)恢复原函数，不回退业务历史，也不会撤销此前已生效的恢复操作。回退后不再具备数据库更新前的最后时刻检查。复核[锁后到期与回执](../../backend/tests/test_scheduled_resume_deadline.py)及[恢复预检用例](../../backend/tests/test_scheduled_task_changeset_adapter.py)。

## 发布与回滚

迁移 402 前停稳所有旧会话和定时投递消费者，核清在途请求。禁止新旧消费者混跑。`402_delivery_evidence.sql` 为 `conversation_deliveries` 和 `scheduled_task_deliveries` 增加 `delivery_evidence`，按 `delivery_item_evidence` 保存逐项事实。核对函数定义和回执后再启用匹配的消费者。

回退前同样停稳消费者并保留证据。`rollback/402_delivery_evidence_rollback.sql` 遇正在投递、旧队列有尝试却缺证，或新增证据无法核实为完整受理时拒绝回退。保留现场核对目标与原回执，不得清空未决证据、手改成功或单独启用旧消费者。

## 验证

- 对照发送前断连与发送后超时，前者仅在明确可重试时补送，后者不自动重发。
- 进程重启不丢失 pending/delivering（租约过期）记录；
- 同一运行和目标只能有一条 Outbox 记录；
- 立即执行与扫描器竞争时只有一个领取者；
- 一次性任务恢复不调用 cron 计算。
