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
- 一次性任务恢复不读取空的 `cron_expr`；以 `run_at`（过期时立即）重新领取。
- Redis 直推仍服务其他历史 best-effort 通道，但定时任务结果和失败告警不再经过它。

## 发布与回滚

迁移 402 前停稳所有旧会话和定时投递消费者，核清在途请求。禁止新旧消费者混跑。`402_delivery_evidence.sql` 为 `conversation_deliveries` 和 `scheduled_task_deliveries` 增加 `delivery_evidence`，按 `delivery_item_evidence` 保存逐项事实。核对函数定义和回执后再启用匹配的消费者。

回退前同样停稳消费者并保留证据。`rollback/402_delivery_evidence_rollback.sql` 遇正在投递、旧队列有尝试却缺证，或新增证据无法核实为完整受理时拒绝回退。保留现场核对目标与原回执，不得清空未决证据、手改成功或单独启用旧消费者。

## 验证

- 对照发送前断连与发送后超时，前者仅在明确可重试时补送，后者不自动重发。
- 进程重启不丢失 pending/delivering（租约过期）记录；
- 同一运行和目标只能有一条 Outbox 记录；
- 立即执行与扫描器竞争时只有一个领取者；
- 一次性任务恢复不调用 cron 计算。
