# 有状态代码执行（Stateful Code Execution）

## 文件读取与内核边界

有权查找资源、看见附件或取得单件分析结果，均不能直接授权代码读取整个工作区。仅在本次有代码执行权限且具备实际环境要求的读权时，才可以使用真实路径。拒绝或权限收窄后不能靠缓存、历史来源或重放重新取得超出范围的内容。普通交互内核要求整区读权。单件分析只在下述专用入口访问隔离副本。

[Web 生成请求](../../backend/schemas/message.py)的顶层和 `params` 均不能传入内部字段 `resource_access`、`resource_access_boundary`、`resource_versions`。出现这些字段时返回 `WORKSPACE_SCOPE_UNAVAILABLE`。[入队](../../backend/services/handlers/chat/actor_enqueue.py)和[恢复](../../backend/services/handlers/chat/executor.py)同样拒绝残留字段。普通聊天不签发单件许可。下面的专用入口单独校验本人选择与原件版本。

[执行器](../../backend/services/sandbox/executor.py)按[工作区范围](../../backend/services/sandbox/workspace_scope.py)核对执行器与宿主的当前权限，提交前、回传前、上传前和扫描漏报产物前再次检查。撤权后查询历史与核对原操作也受当前权限约束，结果未确认时不得重新派发。

[回执可见性核对](../../backend/services/tools/resource_access.py)依据同轮消息顺序与调用 ID 追踪受限结果派生的后续调用。模型和用户看到的副本同步隐藏相关正文、参数、附件和业务回执，保留调用 ID、工具名、状态与不可重发提示。同批已发起的并行调用独立判断，后续汇总仍可能引用受限结果。原账本、检查点和已交付历史保持原样。

受限回执需要隐藏正文时，只有[聊天引擎](../../backend/services/handlers/chat/execution_engine.py)确认本批调用 ID 同时出现在宿主输入拒绝记录和实际拦截名单中，才给本批新增的 `role=tool` 回执标记拒绝码。此时替换正文仅保留 `ok=false`、宿主提供的 `code` 和 `submission_state=not_dispatched`。工具自报的错误和 `tool_step` 卡片不适用此例外。

## 单文件分析的四项门槛

**候选实现，默认关闭。** [开关检查](../../backend/services/single_file_turn.py)要求 `single_file_turn_enabled`、Web Actor、`model_directed` 协议、文件工作区、沙盒及 Linux 隔离环境同时就绪。四项独立验收和同版复核完成前保持关闭。以下约束仅适用于 `single_file_v1`。后文的变量保留和会话内核复用仅适用于普通模式。

[本人 Web 面板](../../frontend/src/components/chat/SingleFilePanel.tsx)在新空会话提交一个工作区相对路径和问题。仅支持 CSV、TSV 原件，最大 10 MiB。选择前应明确告知用户，本轮聊天模型可见相对路径、结构、样本和分析结果。一个会话仅接一个受限任务，分析另一份文件须另开会话。切换 Skill 或重连不能扩大范围。

[接口](../../backend/api/routes/single_file_turn.py)相对路径为 `/conversations/{id}/messages/single-file/v1`。[客户端](../../frontend/src/services/singleFile.ts)先用 `GET /capabilities` 区分入口可用性与会话受限状态。用 `POST /select` 提交原样路径取得 `single_file_ref`，它仅定位原件。用 `POST /generate` 连同问题和幂等键提交。通过 `GET /result` 查看当前可见结果，通过 `POST /revoke` 撤回。关闭新接单后仍可请求撤回。

| 验收门槛 | 需要核对的行为 |
|---|---|
| 入队和防重 | [入队](../../backend/services/handlers/chat/actor_enqueue.py)在同一事务建立受限任务与许可，绑定本人、组织、会话、轮次、消息、输入修订、原件、权限版本与到期点。许可按准备时刻起算 15 分钟。并发抢占空会话、请求键冲突、缓存清除及提交后断线均须核对原单，重送不续期。普通消费者不得领取受限任务。 |
| 在途权限和原件版本 | [专用会话](../../backend/services/handlers/chat/single_file_session.py)用当前执行令牌核对运行租约、许可与现权。[原件读取](../../backend/services/agent/original_file_analysis.py)核对签名引用中的版本和冻结的 SHA-256。等锁、复制、启动、再次请求模型及结果交付期间分别验证撤权、过期、失租和同内容换版，条件失效即停止，不退回普通内核。 |
| 工具和任务隔离 | 仅提供 `code_execute`。通过[一次性内核](../../backend/services/sandbox/single_file.py)在 [nsjail](../../backend/services/sandbox/single_file_jail.py) 中只读挂载单件副本，按原相对路径访问。每次调用独立，使用 `print` 返回文字。禁用联网、写回、上传和跨次变量。停止时先向仍在运行的 nsjail 发送 SIGTERM，最多等待 2 秒，让它回收子进程并清理 cgroup。超时且进程仍存活时，确认它是独立进程组组长才向整组发送 SIGKILL，否则只终止该进程。用不同用户同名文件、同账号并发、原操作重复认领与异常退出检查结果隔离和清理。 |
| 交付和撤回 | 普通历史仅用于核对状态。查看正文时重新核对本人、组织、许可和原件，只有 `available` 携带文字。`unavailable` 不证明操作未执行，不得据此重发。撤回后清空许可中的结果与令牌，恢复权限不能复活旧许可。核对断线、历史、重放和普通相邻会话，禁止暴露下载链接。撤回无法收回已经发送的内容。 |

[单件会话](../../backend/services/handlers/chat/single_file_session.py)在授权有效、账本回执匹配时区分明确未提交、已确认的内核失败与执行结果未知。明确失败向模型提供公开错误及提交状态，账本外层成功表示收到了确定回执，分析是否成功看内层状态。原始异常内容不写入单件回执。结果未知时停止，不能自动重放、扩大读取范围或复用旧许可。

### 迁移 415 与回退

[415 正向脚本](../../backend/migrations/415_single_file_turn.sql)要求暂停 Actor 消费者并在事务内安装。原任务的 `tasks.workspace_mode` 默认 `ordinary`。新增 `message_generation_requests.single_file_ref`、`single_file_turn_grants` 和 `tool_invocations.single_file_started_at`，分别记录选件、逐单许可与原操作启动事实。复用 277 串行领取机制，受限任务经 `claim_next_single_file_turn_v1` 领取。升级须核对角色、函数权限、普通领取与受限领取的隔离，确认所有消费者兼容后再考虑开放入口。

回退先停新接单并隔离遗留任务。[逆向脚本](../../backend/migrations/rollback/415_single_file_turn_rollback.sql)发现任何许可（含已撤销）、非普通任务或带单件引用的请求时，抛出 `SINGLE_FILE_COMPATIBLE_RUNTIME_REQUIRED`。此时保留兼容运行版本和原始证据，不能删除许可或改写任务模式以强行降级。

核对[事务及领取](../../backend/tests/test_single_file_turn_postgres.py)、[Actor 调用](../../backend/tests/test_single_file_actor_chain.py)、[隔离内核](../../backend/tests/test_single_file_kernel.py)和[网页交付](../../backend/tests/test_single_file_web_acceptance.py)。模拟进程的通过记录不能证明真实 Linux 隔离环境已经验收。

[迁移 417](../../backend/migrations/417_single_file_code_only.sql) 在 415 基础上原位替换 `claim_single_file_operation_v1`，只允许正在执行的 `code_execute` 认领单件操作。事务内先核对原函数属主和调用者权限模式，保留许可、执行历史和已有授权。核验时检查旧工具认领被拒绝、重复认领失败、撤回生效。需要恢复 415 行为时先停接单并核对在途任务，再随兼容应用使用 [417 逆向脚本](../../backend/migrations/rollback/417_single_file_code_only_rollback.sql)。单独回退函数不会恢复已删除的应用工具。

## 表格读取与完整性

`file_analyze` 已从本候选工具目录移除。原件不再经该工具自动清洗、合并工作表或转换成 Parquet。模型根据目标、实际列名和权限决定读取方法。已知可读相对路径时，可在 `code_execute` 里直接使用。仅有文件编号时见[跨轮定位](TECH_文件ID协议化.md#2026-12-31-工作区文件跨轮选择)。旧回执仍按当前权限过滤，不产生新许可。

- [预置 pd](../../backend/services/sandbox/sandbox_worker.py) 的普通 `read_csv`、`read_excel` 省略 `nrows` 时默认最多 2000 行。达到上限会提示，恰好 2000 行也不能推断已读完。`nrows=None` 取消默认行数限制，仍受内存和时间约束。Excel 原件限 100 MiB，多表逐表限行，统计前逐张核实范围、表头与计量单位。另行导入的 pandas 按原生规则执行。
- 预置 `pd.read_excel` 默认使用 Calamine。再次执行 `import pandas as pd` 会替换预置对象。首行标题、第二行表头时，可用 `pd.read_excel(path, sheet_name=0, header=1, nrows=None)`。多表可指定表名列表或 `sheet_name=None`，不同表头分别处理。Excel 不支持 `chunksize`。可按需将核对后的数据写入授权的 Parquet 缓存，复用前检查文件存在、原件版本及覆盖范围，不保证固定存活时长。
- 普通带 staging 的内核用[预置连接](../../backend/services/sandbox/duckdb_excel.py)加载[依赖包](../../backend/requirements.txt)中的 Excel 扩展。扩展与 DuckDB 1.2.2 同版，按平台锁定安装包摘要，保留引擎签名检查。禁止运行时联网安装。仅当 `duckdb_excel_available` 为真时，当前预置连接已核实加载状态和 `read_xlsx` 函数。缺包或不兼容时仍可用预置 pd。新连接不继承此核验。读取 XLSX 时按实际工作表、标题和类型选参数。中间空行可能使默认读取提前结束，使用 `stop_at_empty=false` 时，`COUNT(*)` 可能包含空行。独立核对尾部、有效记录和合计。
- [工具首轮说明](../../backend/services/tools/definitions/code_schemas.py)给出约束和可用条件。[用法查询](../../backend/services/tools/definitions/usage.py)补充分块、Excel、文档解析及纠错示例。预览最多展示 200 行表格，文件交付须核对下载回执。扫描件没有提取到文字时不能推断文件为空。升级依赖时用[预置读取契约测试](../../backend/tests/test_proxy_read_contract.py)执行模型实际拿到的示例，并在匹配平台的断网内核核对扩展。回退时一起恢复版本匹配的依赖和工具说明，原文件无需迁移。
- [CSV 分块](../../backend/services/sandbox/csv_chunks.py) 使用路径和正整数 `chunksize`，可指定 `usecols`、`dtype`、`encoding`。须在同次执行中迭代至末尾。显式分块不套用默认预览行数。若限制了行数、提前退出或未确认读至末尾，应注明实际覆盖，不能上报全量合计。下面的示例假设销售数量是非空整数。

```python
rows = total = 0
for part in pd.read_csv(path, chunksize=50000, usecols=["销售数量"], dtype={"销售数量": "int64"}):
    rows += len(part)
    total += sum(map(int, part["销售数量"]))
print(rows, total)
```

路径全量读取和分块支持单字符 ASCII 分隔符、首行表头或无表头，TSV 可用 `sep="\t"`。按逻辑记录核对原始列数，即使只选部分列也检查整行。引号内的换行不增加记录数。解码失败、列数不符、记录数不一致或不支持的参数会返回错误。模型可依据错误核对编码、分隔符与文件内容，不跳过坏行拼出总数。行数一致仍需核对缺失值、数字类型和业务口径。用已知答案的合成文件验证时，同时比较记录数、分组合计与尾行，并检查异常行恰好跨块的反例。

**定时边界。** [定时宿主](../../backend/services/agent/scheduled_task_agent.py)核对原批准工具集合，含已退役工具的快照须重新预检和授权，不能自动换成代码执行。定时任务的模板和历史目录限制不能证明普通内核仅挂载这些路径。搜索回执、代码执行成功或产物摘要均不足以证明读过指定原件。单件只读入口不支持定时文件交付。

## 当前内核的启动与回收

[`KernelManager`](../../backend/services/sandbox/kernel_manager.py) 启动时开启定期清理，首次使用会话时才创建内核。每个管理器最多容纳 4 个内核，启动中和退出中的进程也占名额。取消启动须等进程退出后才能腾出名额。其他会话有空位时仍可并发启动。

- [Linux 启动参数](../../backend/services/sandbox/kernel_manager.py)仅在已提供 Skill 目录时使用 nsjail 的 `-R <来源>:/skills` 只读挂载。工作区与 staging 按本次模式单独挂载，定时任务只传入[本次隔离副本](TECH_定时任务心跳系统.md#定时沙盒隔离与回执)。
- [内核进程](../../backend/services/sandbox/kernel_worker.py)在外层 nsjail、cgroup 保护下初始化预置变量。普通模式加载已签名 Excel 扩展时，验签可能临时创建线程，因此在初始化后、发送 `__ready__` 和读取任何请求之前施加进程限制。单件模式仍先限进程，再初始化纯文本环境，不加载扩展。[资源限制](../../backend/services/sandbox/sandbox_worker.py)取 32 与继承的有限软硬上限中的最小值设置 `RLIMIT_NPROC`，Linux 设置失败或读回不符时不得就绪。扩展缺失与验签失败仅停用对应能力，不能放宽进程限制或开启联网安装。用[离线扩展测试](../../backend/tests/test_sandbox_excel_environment.py)复核新建、重建及不可用分支，真实挂载和限制另在部署同构环境核验。
- 从子进程创建成功起，普通内核默认等待 10 秒。只有在期限内收到 `__startup__` 的 `imports` 进度，才将同一截止时间延后一次，最多等到第 15 秒。随后须按顺序收到 `setup` 进度和成功的 `__ready__`。兼容直接返回成功就绪帧的旧进程。[单文件内核](../../backend/services/sandbox/single_file_jail.py)仍在 10 秒内核验就绪和挂载证明。进度消息不能触发派发或延长代码执行时间。
- 普通内核启动超时、取消或协议异常时回收已启动的进程。查启动日志中的 `spawn`、`bootstrap`、`imports`、`setup` 分段耗时和停止阶段，不记录子进程标准错误原文。
- 满池时只回收未持锁且最久未活动的内核。没有可回收者、同一会话正在创建或退出、超龄内核仍在执行时，`get_or_create` 返回 `False`，本次未派发。执行器不会另起无状态进程补跑。
- 定时清理逐个复核实例与锁，跳过正在使用的内核，回收已退出、空闲超过 20 分钟或已存活 30 分钟的内核。排队调用取得锁后复核实例、存活状态和寿命，原实例失效时不会改投新实例。执行期间达到寿命上限时，先处理本次执行或取消回执，再销毁内核。
- [执行器](../../backend/services/sandbox/executor.py)每次调用最多派发一次。未派发时为 `submission_state=not_dispatched`。已提交却无法确认结果时为 `uncertain`，禁止自动重放。有内核回执时，`kernel_session` 标明新建（`new`）、复用（`reused`）或重建（`rebuilt`）。只有同一内核仍在用时才可依赖先前变量。

[内核测试](../../backend/tests/test_kernel_manager.py)覆盖启动进度与截止时间、启动取消、满池驱逐、排队失效和超龄收尾。[会话测试](../../backend/tests/test_sandbox_stateful_e2e.py)分别记录首次创建表格和 Word 对象、再次读取的耗时。两次工作内容不同，不能据此计算冷启动提速比例。

### macOS 本机隔离联验的冷启动

[内核进程](../../backend/services/sandbox/kernel_worker.py)发出就绪信号前会导入[沙盒工作进程模块](../../backend/services/sandbox/sandbox_worker.py)。即使任务只要求加法，Matplotlib 首次建立字体缓存时也可能调用 `system_profiler` 扫描字体，耗尽就绪等待时间。仅凭导入阶段较慢，不能断定耗时来自字体扫描。此时用户代码尚未派发。执行阶段超时须另查提交状态和内核回执。

首次联验前，参照[后端测试预热流程](../../scripts/ci/release_tests.py)中的 `WARM`，用与内核相同的 Python 解释器、`PATH` 和[子进程环境](../../backend/services/sandbox/functions.py)，在相同隔离权限下提前导入 `matplotlib.font_manager`。确认本次专用的 `MPLCONFIGDIR` 已生成字体索引，再核对内核复用了该索引且在原时限内就绪。预建耗时和就绪耗时分别记录。共享热更新入口未自动执行这一步。

## 当前代码输入与执行回执

[`code_execute`](../../backend/services/tools/definitions/code_schemas.py) 接受同步 Python 代码。使用 `print()` 输出文字。沙盒不支持 `await`、`async for` 或 `async with` 语法，顶层也不例外。

已有同版本、覆盖所需范围且可读的 Parquet 时，可使用预置的 DuckDB 1.2.2 受限连接。用 `con = duckdb.default_connection`，将可读路径作为参数绑定。先用 `con.execute('DESCRIBE SELECT * FROM read_parquet(?)', [path]).fetchall()` 核对真实列名，再按需筛选、聚合。列名和别名用双引号，别名显式写 `AS "行数"`，避免与关键字冲突。遇到错误时根据实际异常和行号修正，核实变量是否仍在，避免重复已完成的写入。

普通内核把 `emit_*` 函数注入全局作用域。在 `code_execute` 的 `code` 内直接调用，无需导入 `chat_tools`，也不能把这些函数作为独立工具派发。单文件受限模式仍只允许文字输出。

[`_exec_code`](../../backend/services/sandbox/sandbox_worker.py) 分别返回执行状态 `status`、文本 `stdout` 和产物 `emit_payloads`。例如，正常打印“❌ 2 条不合格”或“⏱ 用时 3 秒”时，状态均为 `ok`。[内核进程](../../backend/services/sandbox/kernel_worker.py)只截断过长的文本，保留执行分支给出的状态和独立产物。

[执行器](../../backend/services/sandbox/executor.py)在提交内核前做 AST 检查。明确拒绝时返回 `TOOL_ARGUMENTS_INVALID` 和 `not_dispatched`。[聊天纠错](../../backend/services/handlers/chat/tool_argument_repairs.py)核实当前工具、调用编号、执行允许、处理器正常返回、业务未派发且可纠正等事实后，将该拒绝计入同一输入版本的既有预算。同一采样轮同一目标只计一次，上限为 3。由模型根据错误调整参数，不由宿主修改代码或自动重放。取消、缓存、回放、执行结果不确定以及已提交后的失败不能按这条路径计入。参见[提交前拒绝与矛盾回执测试](../../backend/tests/test_returned_input_repair.py)。

代码校验失败或一般运行异常返回 `error`，执行期间捕获 `TimeoutError` 时返回 `timeout`，捕获用户中断时返回 `interrupted`。内核返回的部分产物不能证明执行成功或文件已交付。超时和中断也不能证明代码没有产生副作用，执行结果未确认时禁止自动重放。

[沙箱进程](../../backend/services/sandbox/sandbox_worker.py)发现输入超过 500 MiB 时给出大小提示。预置的 `pd.read_excel` 和 `pd.read_csv` 在非分块读取中省略 `nrows` 时默认每张表最多读取 2,000 行。Excel 多表读取返回工作表字典，任一返回表达到默认上限即触发限行提示，不累加各表行数。恰有 2,000 行不能证明还有后续行，没有提示也不保证已读全。显式整数（含 0）保持不变，`nrows=None` 仅取消默认限行。

预置读取不额外删除空列或尾部空行，实际行列以底层读取结果为准。按名称选择 Excel 工作表时须提供准确表名，工具不替换为近似名称，也不另读首张表推断表头。表头按读取参数和引擎规则解析。

预置 `pd.read_csv` 的路径全量读取（`nrows=None`）和显式分块共用[严格校验](#表格读取与完整性)。`iterator=True` 也要指定正整数 `chunksize`。仅在创建读取器或直接读取时出现解码错误、且参数中仍无 `encoding` 时，预置读取会按原行数设置尝试 GBK。已指定或检测后写入了编码时，错误直接返回。迭代中的后续解码错误不会触发自动重读，不能把此前返回的块当作完整数据。

未指定分隔符时，预置`pd.read_csv` 依据样本推断分列方式。默认表头和常规解析条件下，即使按逗号能稳定分成多列，也可能存在另一种解释。例如，表头和至少两条完整数据记录按分号也能稳定分成多列，记录边界相同且分号切分点位于原解析的引号外时，读取会停止并提示“CSV 分列依据冲突，请明确指定 sep 或 delimiter。”若样本中一列数据全空，另一种分隔符只在数据中出现且能稳定分出多列，也可能触发同一提示。合法的空列与误拆的文本可能完全相同，仅凭空列无法判断。核实文件格式后，用 `sep` 或 `delimiter` 其中一个明确指定实际分隔符再读取。自动检查只对照有限的分隔符，未提示冲突也不能证明分列正确。

<!-- docs:history -->

## 历史设计

下文保留原设计、伪代码和任务清单。旧示例中的单一 `result` 字段已由[当前执行回执](#当前代码输入与执行回执)取代。旧表中的 `RLIMIT_NPROC=0` 和满池后改用无状态进程的设想均已失效，现行顺序见[启动与回收](#当前内核的启动与回收)，隔离方式见[沙盒安全架构](TECH_沙盒安全架构.md)。

> 版本：v2.0（2026-05-02）
> 状态：技术设计完成，待实施
> 任务等级：A级（涉及 5+ 文件 + sandbox 核心架构 + 新外部依赖 nsjail）

## 背景

当前 code_execute 每次启动全新子进程，变量不保留。用户做财务分析时模型把计算拆成多次调用，每次都要重新读文件，浪费严重（实测 9 次 code_execute 消耗 170K tokens）。

行业标准（ChatGPT Code Interpreter）使用有状态 Kernel，变量跨调用保留。

## 当前架构

```
用户消息 → LLM 生成 code_execute 调用
  → ToolExecutor._code_execute()
  → build_sandbox_executor() 创建 SandboxExecutor
  → SandboxExecutor.execute()
    → 1. validate_code() AST 预检
    → 2. _snapshot_output_files() 文件快照
    → 3. multiprocessing.Process(spawn) 全新子进程
    → 4. sandbox_worker_entry() 执行代码
    → 5. 进程退出，变量销毁
    → 6. _auto_upload_new_files() 检测上传新文件
```

核心文件：
- `backend/services/sandbox/executor.py`（SandboxExecutor，365 行）
- `backend/services/sandbox/sandbox_worker.py`（子进程入口，414 行）
- `backend/services/sandbox/sandbox_constants.py`（白名单模块，115 行）
- `backend/services/sandbox/validators.py`（AST 验证，125 行）
- `backend/services/sandbox/functions.py`（build_sandbox_executor 工厂，73 行）
- `backend/services/agent/tool_executor.py`（_code_execute 调用入口，第 428-499 行）

当前安全模型（7 层防护）：
| 层级 | 措施 | 位置 |
|------|------|------|
| L1 | AST 预检（18 个黑名单模块 + 危险函数） | validators.py |
| L2 | 运行时 import 白名单（43 个允许模块） | sandbox_constants.py |
| L3 | builtins 白名单（25 个安全函数） | sandbox_constants.py |
| L4 | 文件路径白名单（workspace/staging/output） | sandbox_worker.py:325-391 |
| L5 | 环境变量清理（15 组敏感前缀） | sandbox_worker.py:108-113 |
| L6 | 内存限制 RLIMIT_AS 2GB | sandbox_worker.py:120-125 |
| L7 | fork 防护 RLIMIT_NPROC=0 | sandbox_worker.py:128-131 |

## 目标架构

```
用户消息 → LLM 生成 code_execute 调用
  → ToolExecutor._code_execute()
  → SandboxExecutor.execute()
    → 1. validate_code() AST 预检（不变）
    → 2. _snapshot_output_files() 文件快照（不变）
    → 3. KernelManager.get_or_create(conversation_id)
       → 复用已有 nsjail 进程（变量还在）
       → 或降级为无状态 subprocess（Kernel 满时）
    → 4. 通过 stdin/stdout JSON-Line 发送代码、接收结果
    → 5. _auto_upload_new_files() 检测上传新文件（不变）
```

## 评审结论（2026-05-02）

多角色评审共识：
1. 方向正确，有状态执行是行业标准，用户价值明确
2. 安全隔离选 **nsjail**（namespace + cgroups v1/v2 自适配 + seccomp + chroot 四合一）
3. IPC 协议选 **stdin/stdout JSON-Line**（最简单、nsjail 零配置透传）
4. 最多 4 个并发 Kernel（4核8GB 服务器），超出降级无状态
5. 保留现有 L1-L7 安全层作为内层防线，nsjail 作为外层防线

## 核心设计

### 1. IPC 协议（JSON-Line）

主进程通过 stdin 向 kernel_worker 发送请求，kernel_worker 通过 stdout 返回结果。每行一个 JSON。

**请求格式（主进程 → kernel_worker stdin）：**
```json
{"id": "req_001", "code": "import pandas as pd\ndf = pd.read_excel('data.xlsx')\nprint(df.shape)", "timeout": 120}
```

**成功响应（kernel_worker stdout → 主进程）：**
```json
{"id": "req_001", "status": "ok", "result": "(1000, 15)", "elapsed_ms": 230}
```

**错误响应：**
```json
{"id": "req_001", "status": "error", "result": "FileNotFoundError: 'data.xlsx'", "elapsed_ms": 5}
```

**超时响应：**
```json
{"id": "req_001", "status": "timeout", "result": "⏱ 执行超时（120秒）", "elapsed_ms": 120000}
```

### 2. kernel_worker.py（长驻 REPL 进程）

新建文件 `backend/services/sandbox/kernel_worker.py`，预估 ~150 行。

复用现有 sandbox_worker.py 的安全初始化逻辑，改为 REPL 循环：

```
启动：
  _clean_env()                    # 清理敏感环境变量（复用）
  _apply_resource_limits()        # RLIMIT_AS 2GB（复用）
  globals = _build_sandbox_globals()  # 构建沙盒命名空间（复用）
  替换 builtins.open 为 _global_scoped_open（复用）

主循环：
  while True:
      line = sys.stdin.readline()
      if not line: break           # stdin 关闭 = 主进程要求退出

      request = json.loads(line)

      # 每次执行前重置安全关键项（防跨调用篡改）
      globals["__builtins__"] = SAFE_BUILTINS.copy()
      builtins.open = _global_scoped_open
      builtins.__import__ = restricted_import

      # 执行代码（复用 _exec_code，支持 sys.settrace timeout）
      result = _exec_code(request["code"], globals, request["timeout"])

      # 路径隐藏 + 截断（复用）
      result = hide_paths(result)
      result = truncate_result(result, max_result_chars)

      # 返回结果
      response = {"id": request["id"], "status": "ok", "result": result}
      sys.stdout.write(json.dumps(response) + "\n")
      sys.stdout.flush()

      # globals 中用户定义的变量（df, fig 等）保留到下次调用
```

关键设计点：
- `sandbox_globals` 在进程生命周期内持续存在 → 变量跨调用保留
- `__builtins__` 和 `builtins.open`/`__import__` 每次执行前重置 → 防止用户在第一次执行时覆盖安全函数，第二次执行时绕过检查
- `_exec_code` 的 `sys.settrace` timeout 机制不变 → 超时只中断当前执行，不杀进程
- matplotlib `plt.close("all")` 每次执行后调用 → 防止 figure 泄漏
- 字体缓存在进程启动时预热一次 → 后续执行不再重复加载

### 3. KernelManager（进程池管理）

新建文件 `backend/services/sandbox/kernel_manager.py`，预估 ~200 行。

```python
class KernelManager:
    MAX_KERNELS = 4              # 最大同时存活 Kernel 数（4核8GB 服务器）
    IDLE_TIMEOUT = 1200          # 空闲 20 分钟回收
    MAX_LIFETIME = 1800          # 最大存活 30 分钟（强制重建，防内存泄漏）

    async def get_or_create(
        self,
        conversation_id: str,
        workspace_dir: str,       # 宿主机路径
        staging_dir: str,         # 宿主机路径
        output_dir: str,          # 宿主机路径
    ) -> Optional[Kernel]:
        """获取或创建 Kernel，返回 None 表示降级为无状态"""

    async def execute(
        self,
        conversation_id: str,
        code: str,
        timeout: float,
    ) -> tuple[str, str]:         # (status, result)
        """向 Kernel 发送代码并等待结果"""

    async def shutdown(self, conversation_id: str) -> None:
        """销毁指定 Kernel"""

    async def cleanup_idle(self) -> None:
        """定时任务调用：清理空闲和超龄 Kernel"""

    def active_count(self) -> int:
        """监控用：当前活跃 Kernel 数"""
```

**Kernel 数据结构：**
```python
@dataclass
class Kernel:
    conversation_id: str
    process: asyncio.subprocess.Process  # nsjail 包裹的 kernel_worker
    lock: asyncio.Lock                   # 串行执行锁（防并发竞态）
    created_at: float                    # 创建时间
    last_active: float                   # 最后活跃时间
    host_workspace: str                  # 宿主机 workspace 路径（文件上传用）
    host_staging: str                    # 宿主机 staging 路径
    host_output: str                     # 宿主机 output 路径
```

**降级逻辑：**
```
get_or_create(conv_id):
    1. if conv_id in _kernels and process alive:
         return existing kernel（更新 last_active）
    2. if len(_kernels) < MAX_KERNELS:
         spawn new nsjail + kernel_worker
         return new kernel
    3. else:
         尝试驱逐最久空闲的 Kernel
         if 驱逐成功:
             spawn new kernel
             return new kernel
         else:
             return None → executor fallback 到无状态 subprocess
```

**定时清理（每 60 秒）：**
```
cleanup_idle():
    for kernel in _kernels:
        if now - kernel.last_active > IDLE_TIMEOUT:
            shutdown(kernel)  # 空闲超时
        elif now - kernel.created_at > MAX_LIFETIME:
            shutdown(kernel)  # 超龄强制重建
```

**崩溃检测与恢复：**
- 每次 execute() 前检查 `process.returncode is not None` → 进程已死亡
- 自动移除死亡 Kernel，下次 get_or_create 时重建
- 返回"环境已重置，变量已清空，请重新执行"

**生命周期管理：**
- 在 `main.py` lifespan 中初始化 KernelManager（与 BackgroundTaskWorker 同模式）
- 启动时创建 cleanup_idle 定时任务
- shutdown 时遍历销毁所有 Kernel

### 4. SandboxExecutor 改造

修改 `executor.py`，execute() 新增有状态分支：

```
execute(code, description):
    1. validate_code(code)                    # AST 预检（不变）
    2. _snapshot_output_files()               # 文件快照（不变）
    3. _backup_existing_files()               # 文件备份（不变）

    4. # 新增：尝试有状态执行
       if self._kernel_manager:
           kernel = await self._kernel_manager.get_or_create(
               self._conversation_id,
               self._workspace_dir, self._staging_dir, self._output_dir
           )
           if kernel:
               status, result = await self._kernel_manager.execute(
                   self._conversation_id, code, self._timeout
               )
           else:
               # 降级：Kernel 满，走无状态 subprocess
               result = await self._run_in_subprocess(code)
       else:
           # 降级：KernelManager 不可用，走无状态 subprocess
           result = await self._run_in_subprocess(code)

    5. _dedup_overwritten_files()             # 文件去重（不变）
    6. _auto_upload_new_files()               # 自动上传（不变）
    7. return result
```

关键：步骤 1/2/3/5/6/7 完全不变，对外接口 `execute(code, description) → str` 不变。

### 5. nsjail 安全隔离

**选型理由：**

| 方案 | 淘汰原因 |
|------|---------|
| Firecracker 微虚拟机 | 需要 KVM + 复杂运维，杀鸡用牛刀 |
| gVisor | 需要容器化环境，项目无 Docker |
| Docker 容器 | 启动慢（秒级），需引入 Docker 依赖 |
| seccomp 单独用 | numpy 依赖 mmap/futex，白名单维护噩梦 |
| 仅 cgroups | 只管资源限制，不防文件逃逸/网络 |
| **nsjail** | **四合一，单文件部署，Google 出品** |

**nsjail 配置（deploy/sandbox.cfg）：**

```protobuf
name: "sandbox"
mode: ONCE
hostname: "sandbox"
time_limit: 0                    # 不限（由应用层控制 MAX_LIFETIME）

# --- 文件系统隔离 ---
mount { src: "/usr"                dst: "/usr"        is_bind: true  rw: false }
mount { src: "/lib"                dst: "/lib"        is_bind: true  rw: false }
mount { src: "/lib64"              dst: "/lib64"      is_bind: true  rw: false }
mount { src: "/etc/alternatives"   dst: "/etc/alternatives" is_bind: true rw: false }
mount { src: "/etc/mime.types"     dst: "/etc/mime.types"   is_bind: true rw: false }
mount { src: "/usr/share/zoneinfo" dst: "/usr/share/zoneinfo" is_bind: true rw: false }
# Python venv 只读
mount { src: "/var/www/everydayai/backend/venv" dst: "/venv" is_bind: true rw: false }
# workspace/staging/output 可写（运行时通过命令行参数动态指定）
# -B {host_workspace}:/workspace
# -B {host_staging}:/staging
# -B {host_output}:/output
mount { dst: "/tmp" fstype: "tmpfs" rw: true }
mount { dst: "/proc" fstype: "proc" rw: false }

# --- 资源限制 (cgroups v1/v2 自动探测) ---
detect_cgroupv2: true
cgroup_mem_max: 1073741824           # 1GB per Kernel
cgroup_pids_max: 32                  # 最多 32 线程（numpy 需要）
cgroup_cpu_ms_per_sec: 800           # 80% 单核

# --- 网络隔离 ---
clone_newnet: true                   # 完全断网

# --- UID 映射 ---
uidmap { inside_id: "1000" outside_id: "1000" count: 1 }
gidmap { inside_id: "1000" outside_id: "1000" count: 1 }

# --- 资源硬限制 ---
rlimit_as: 2048                      # 2GB 虚拟内存
rlimit_fsize: 512                    # 单文件最大 512MB
rlimit_nproc: 0                      # 禁止 fork
```

**启动命令（KernelManager 内部）：**
```bash
nsjail --config /var/www/everydayai/deploy/sandbox.cfg \
    -B {host_workspace}:/workspace \
    -B {host_staging}:/staging \
    -B {host_output}:/output \
    -- /venv/bin/python3 -u /venv/lib/.../kernel_worker.py \
       /workspace /staging /output
```

注意：kernel_worker 接收的路径参数是 **jail 内路径**（`/workspace`、`/staging`、`/output`），不是宿主机路径。`_global_scoped_open` 的白名单用这些 jail 内路径构建，与 `os.path.realpath()` 结果一致。

**路径映射（双套路径）：**

| 用途 | 路径 | 谁使用 |
|------|------|--------|
| 宿主机路径 | `/mnt/oss-workspace/workspace/org/{org_id}/{user_id}/` | 主进程（文件上传、快照对比） |
| jail 内路径 | `/workspace`、`/staging`、`/output` | kernel_worker（代码执行、文件读写） |

KernelManager 的 Kernel 数据结构同时记录两套路径：`host_workspace`（给 executor 文件上传用）和 jail 内路径（给 kernel_worker 用）。

**nsjail fallback：**
如果 nsjail 二进制不存在或启动失败，KernelManager 降级为直接启动 `python3 kernel_worker.py`（无 jail），日志告警。现有 L1-L7 安全层仍然生效。

### 6. 孤儿进程清理

**问题**：FastAPI 主进程崩溃时，nsjail 子进程可能变成孤儿。

**解决方案：PR_SET_PDEATHSIG 双重保险**

```python
import ctypes, signal

def _set_pdeathsig():
    """父进程死亡时自动 SIGTERM 子进程（Linux only）"""
    PR_SET_PDEATHSIG = 1
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM)

# KernelManager 启动 nsjail 时
process = await asyncio.create_subprocess_exec(
    "nsjail", "--config", cfg_path, "--", "python3", "-u", "kernel_worker.py", ...,
    stdin=asyncio.subprocess.PIPE,
    stdout=asyncio.subprocess.PIPE,
    stderr=asyncio.subprocess.PIPE,
    preexec_fn=_set_pdeathsig,
)
```

信号链：主进程死 → nsjail 收 SIGTERM → nsjail 内 kernel_worker 也被杀。

**KernelManager 启动时清理残留：**
- 检查 `/sys/fs/cgroup/memory/NSJAIL/` 下是否有残留 cgroup
- 清理残留（nsjail 正常退出会自动清理，异常退出可能残留）

### 7. 安全模型（纵深防御）

有状态模式下的完整安全分层：

| 层级 | 措施 | 防护目标 | 来源 |
|------|------|---------|------|
| **外层：nsjail** | namespace + cgroups + chroot | 文件系统逃逸、网络访问、资源耗尽 | 新增 |
| L1 | AST 预检 | 快速拦截明显恶意代码 | 保留不变 |
| L2 | import 白名单 | 阻止危险模块导入 | 保留不变 |
| L3 | builtins 白名单 | 禁止 eval/exec/getattr | 保留不变 + **每次执行前重置** |
| L4 | 文件路径白名单 | 限制文件访问范围 | 保留不变（用 jail 内路径） |
| L5 | 环境变量清理 | 防止凭证泄露 | 保留不变 |
| L6 | RLIMIT_AS 2GB | 内存硬限制 | 保留不变 |
| L7 | RLIMIT_NPROC=0 | 禁止 fork | 保留不变（在 nsjail 内设置） |

**有状态特有的安全措施：**
- `__builtins__` 每次执行前重置 → 防止用户跨调用篡改安全函数
- `builtins.open` 每次执行前重置 → 防止用户覆盖文件访问控制
- `builtins.__import__` 每次执行前重置 → 防止用户绕过 import 白名单
- cgroups memory 限制 → 按主机实际 v1/v2 建立内存、CPU 与 PID 限额，触及上限时 KernelManager 自动重建
- MAX_LIFETIME 30 分钟 → 防止长期内存泄漏积累

## 边界场景处理

| 场景 | 处理策略 | 涉及模块 |
|------|---------|---------|
| Kernel OOM/段错误 | 检测 process.returncode，自动重建，返回"环境已重置" | KernelManager |
| Kernel 空闲超时（20分钟） | cleanup_idle 定时扫描，超时销毁释放资源 | KernelManager |
| 达到最大 Kernel 数（4个） | 驱逐最久空闲的；仍满则降级无状态 subprocess | KernelManager + SandboxExecutor |
| nsjail 启动失败 | fallback 为裸 subprocess + 日志告警 | KernelManager |
| 主进程崩溃/重启 | PR_SET_PDEATHSIG 自动杀子进程；主进程重启后从空状态开始 | KernelManager + preexec_fn |
| 并发请求同一 conversation | Kernel 内 asyncio.Lock 排队执行 | Kernel.lock |
| 用户代码死循环 | sys.settrace timeout 中断当前执行，不杀 Kernel 进程 | kernel_worker |
| 用户代码污染 builtins | 每次执行前重置 builtins/__import__/open | kernel_worker |
| Kernel 内存持续增长 | cgroups v1/v2 自适配内存限制 + MAX_LIFETIME 30 分钟强制重建 | nsjail + KernelManager |
| 服务器重启 | systemd 拉起主进程，Kernel 按需创建 | systemd |

## 文件结构

### 新增文件
- `backend/services/sandbox/kernel_manager.py`：Kernel 进程池管理（~200 行）
- `backend/services/sandbox/kernel_worker.py`：长驻 REPL 进程（~150 行）
- `deploy/sandbox.cfg`：nsjail 配置文件
- `deploy/install_nsjail.sh`：nsjail 编译安装脚本

### 修改文件
- `backend/services/sandbox/executor.py`：execute() 新增有状态分支
- `backend/services/sandbox/functions.py`：build_sandbox_executor 注入 KernelManager
- `backend/services/agent/tool_executor.py`：timeout 语义微调（从进程生命周期 → 单次执行）
- `backend/main.py`：lifespan 中初始化/清理 KernelManager
- `deploy/everydayai-backend.service`：启用 systemd 安全加固

### 不变的文件
- `backend/services/sandbox/validators.py`：AST 预检逻辑不变
- `backend/services/sandbox/sandbox_constants.py`：白名单/黑名单不变
- 文件上传机制：snapshot diff + auto_upload 在主进程执行，不受 nsjail 影响
- 图片尺寸提取：主进程用宿主机路径读取，不受影响

## 连锁修改清单

| 改动点 | 影响文件 | 必须同步修改 |
|-------|---------|------------|
| 新增 KernelManager | kernel_manager.py（新建） | 进程池 + 超时回收 + 降级 |
| 新增 kernel_worker | kernel_worker.py（新建） | REPL 循环 + builtins 重置 |
| 新增 nsjail 配置 | deploy/sandbox.cfg（新建） | cgroups v1/v2 自动探测 + namespace |
| SandboxExecutor.execute() | executor.py | 有状态分支 + fallback |
| build_sandbox_executor | functions.py | 注入 KernelManager |
| _code_execute timeout | tool_executor.py:454-457 | 语义从进程生命周期 → 单次执行 |
| RLIMIT_NPROC 设置位置 | sandbox_worker.py:128-131 | 改在 nsjail 内设置 |
| main.py lifespan | main.py | 初始化/清理 KernelManager |
| 提示词切换 | agent 提示词 | 无状态 → 有状态 |
| systemd 加固 | everydayai-backend.service | 启用安全选项 |
| nsjail 安装 | deploy/install_nsjail.sh（新建） | 编译安装 + 依赖 |

## 服务器环境

| 项目 | 值 |
|------|-----|
| 系统 | Alibaba Cloud Linux 3（RHEL 8 系） |
| 内核 | 5.10.134（满足 nsjail 要求的 4.6+） |
| CPU | 4 核 |
| 内存 | 7.3GB |
| Python | 3.11.13 |
| cgroups | v1（memory/pids/cpu 控制器均可用） |
| user namespace | 已启用（max=29760） |
| 包管理 | dnf |

**需要安装的依赖（写入 install_nsjail.sh）：**
```bash
dnf install -y epel-release
dnf install -y gcc-c++ protobuf-compiler libnl3-devel libcap-devel make
# 编译 nsjail
git clone https://github.com/google/nsjail.git /opt/nsjail-src
cd /opt/nsjail-src && make && cp nsjail /usr/local/bin/
```

**systemd 安全加固（deploy/everydayai-backend.service）：**
```ini
User=everydayai                  # 不再用 root
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
```

## 提示词

### 有状态版本（改造完成后切换）

```
### code_execute — Python 计算环境

有状态沙盒：同一对话内变量跨调用保留。
第一次读取的 DataFrame 后续可以直接使用，不需要重复读文件。

核心能力：
- 可用库：pd, plt, Path, math, json, datetime, Decimal, Counter, io
- 变量在对话期间持续存在（df, fig, result 等下次调用仍可用）
- 生成的文件写到 OUTPUT_DIR，平台自动检测上传
- 图表用 plt.savefig(OUTPUT_DIR + '/图.png', dpi=150, bbox_inches='tight')
- 写 Excel 用 engine='xlsxwriter'
- 用 print() 输出文本结果

使用方式：
- 第一步：读文件 + 初步探索（df = pd.read_excel(...)、df.head()、df.describe()）
- 后续步骤：直接操作已有变量（df.groupby(...)、df.plot(...)）
- 每步都可以 print 中间结果，根据结果决定下一步

注意事项：
- 环境可能因超时被重置，如果变量不存在请重新读取文件
- 不要用 code_execute 读取大数据文件——大文件用 data_query 查询后再操作
- 禁止 import os/sys
```

### 当前无状态版本（过渡期，commit f7a16fb 已 revert 为此版本）

```
### code_execute — 计算与文件生成

无状态沙盒：每次调用都是全新进程，变量不保留。
所有计算必须写在一段代码中一次完成——读文件、计算、输出、导出放在同一次调用里。

核心能力：
- 可用库：pd, plt, Path, math, json, datetime, Decimal, Counter, io
- 生成的文件写到 OUTPUT_DIR，平台自动检测上传
- 图表用 plt.savefig(OUTPUT_DIR + '/图.png', dpi=150, bbox_inches='tight')
- 写 Excel 用 engine='xlsxwriter'
- 用 print() 输出文本结果

注意事项：
- 不要用 code_execute 读取大数据文件——大文件用 data_query 查询
- 禁止 import os/sys
```

## 开发任务拆分

### Phase 1：kernel_worker 长驻 REPL（纯 Python，无 nsjail）
- [ ] 1.1 新建 kernel_worker.py：stdin/stdout JSON-Line 循环 + 复用 _build_sandbox_globals / _exec_code / _clean_env
- [ ] 1.2 每次执行前重置 builtins/__import__/open
- [ ] 1.3 单元测试：通过 subprocess 启动 kernel_worker，发送多次代码，验证变量跨调用保留

### Phase 2：KernelManager 进程池
- [ ] 2.1 新建 kernel_manager.py：get_or_create / execute / shutdown / cleanup_idle
- [ ] 2.2 asyncio 定时任务：每 60 秒扫描 idle kernel，超时回收
- [ ] 2.3 降级逻辑：超出 MAX_KERNELS 时 fallback 无状态
- [ ] 2.4 崩溃检测：process.returncode 非 None 时自动重建
- [ ] 2.5 PR_SET_PDEATHSIG：preexec_fn 设置父死子死
- [ ] 2.6 单元测试：并发请求、超时回收、崩溃恢复、降级

### Phase 3：SandboxExecutor 集成
- [ ] 3.1 executor.execute() 新增有状态分支
- [ ] 3.2 functions.py 注入 KernelManager（单例，lifespan 管理）
- [ ] 3.3 main.py lifespan 初始化/清理 KernelManager
- [ ] 3.4 tool_executor.py timeout 语义调整
- [ ] 3.5 集成测试：端到端 code_execute → kernel → 结果 → 文件上传

### Phase 4：nsjail 隔离
- [ ] 4.1 编写 install_nsjail.sh：在 Alibaba Cloud Linux 3 上编译安装
- [ ] 4.2 编写 sandbox.cfg：cgroups v1 + namespace + 文件系统挂载
- [ ] 4.3 KernelManager 启动命令改为 nsjail 包裹
- [ ] 4.4 双套路径映射：宿主机路径（文件上传用）+ jail 内路径（kernel_worker 用）
- [ ] 4.5 nsjail fallback：二进制不存在时降级为裸 subprocess
- [ ] 4.6 服务器部署验证：安装 nsjail + pandas/matplotlib 测试

### Phase 5：systemd 加固 + 提示词切换
- [ ] 5.1 启用 systemd 安全选项（NoNewPrivileges、ProtectSystem 等）
- [ ] 5.2 提示词从无状态切换为有状态版本
- [ ] 5.3 全量回归测试

### Phase 6：监控 + 文档
- [ ] 6.1 日志：Kernel 创建/销毁/降级/崩溃恢复事件
- [ ] 6.2 更新 TECH_ARCHITECTURE.md
- [ ] 6.3 更新 PROJECT_OVERVIEW.md、FUNCTION_INDEX.md

## 依赖变更

**服务器安装（非 Python 依赖）：**
- nsjail：从源码编译
- 编译依赖：gcc-c++、protobuf-compiler、libnl3-devel、libcap-devel、make（通过 dnf + epel-release 安装）

**Python 依赖：无新增。** kernel_worker 复用现有 sandbox 代码。

## 部署与回滚策略

**部署步骤：**
1. 服务器执行 install_nsjail.sh 编译安装（一次性）
2. 部署新代码（deploy.sh 正常流程）
3. systemctl restart everydayai-backend

**回滚方案：**
- 代码级回滚：revert commit 即可
- nsjail 不可用时自动 fallback 为无状态 subprocess（内置降级）
- 无数据库迁移需要回滚
- nsjail 安装不影响其他服务（独立二进制文件）

## 风险评估

| 风险 | 严重度 | 缓解措施 |
|-----|--------|---------|
| nsjail 在 Alibaba Cloud Linux 3 编译失败 | 中 | Phase 4 先在服务器测试编译；失败则 fallback 为无 nsjail 的长驻进程 + 现有 L1-L7 |
| 长驻进程内存泄漏 | 中 | cgroups v1 memory 1GB + MAX_LIFETIME 30 分钟强制重建 |
| 并发 Kernel 超出内存 | 低 | MAX_KERNELS=4 × 1GB < 8GB，且有降级策略 |
| kernel_worker 执行阻塞 stdin | 低 | sys.settrace timeout 保证单次执行有上限 |
| 用户跨调用篡改安全函数 | 低 | builtins/__import__/open 每次执行前重置 |

## 参考

- ChatGPT Code Interpreter：Firecracker 微虚拟机 + 20 分钟超时
- Replit：gVisor 用户态内核 + 容器
- Google Colab：GCE 虚拟机 + 容器
- JupyterHub：Docker/K8s 容器
- nsjail：https://github.com/google/nsjail（Google 出品，轻量级沙盒）
- 当前项目 sandbox：`backend/services/sandbox/`
