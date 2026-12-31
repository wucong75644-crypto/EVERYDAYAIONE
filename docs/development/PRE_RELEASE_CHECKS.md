# 检查与影响分析

本地开发与发布的测试选择、复用和失败处理见 [本地测试记录](APPROVED_DELIVERY.md#本地测试记录)。生产发布共用该文档中的受控入口，个人云端加 `--cloud`。

## 可选 GitHub 检查

[工作流](../../.github/workflows/pre-release-checks.yml) 使用 [分类器](../../scripts/ci/check_scope.py) 和 [执行器](../../scripts/ci/run.py)。scoped 按差异分档，shadow 展示分类并执行完整 CI 范围，full 强制完整 CI 范围。检查结果只作补充，不能代替本地候选核验或授予生产权限。旧发布请求与验证标签流程已停用。

## 检查范围

分类依据是最终候选相对检查时 `origin/main` 的**全部差异**，不是最后一次提交；基座必须是候选祖先。新增、删除、重命名两侧和类型变化都纳入。分类同时执行 `git diff --check` 和敏感路径检查；分类失败直接阻断。

| 档位 | 范围 | 执行内容 |
| --- | --- | --- |
| 轻量 | `docs/` 下普通 Markdown/TXT，以及根目录、前后端 README | 基础检查；不部署应用 |
| 常规前端 | 非核心 `frontend/src/` 或 `frontend/public/` | 相关测试＋TypeScript/Vite 构建；不运行后端检查 |
| 常规后端 | 已审查的 mock 回归映射内的模块 | 独立环境安装、pip check、配置生成、Python 语法检查和映射测试；不初始化数据库或启动服务 |
| 完整 | 核心模块、共享契约、登录权限、调度、依赖、数据库、发布脚本，以及其他未映射改动 | 前后端并行运行现有完整发布前检查 |

前端共享 services、schemas、stores、contexts、types、config、constants、测试启动配置、应用入口及名称涉及 auth/permission/scheduled/protocol 的文件均走完整检查。运行时代码的删除、重命名或类型变化也走完整检查。代码内注释仍按所在代码文件分类，不做可能误判的文本猜测；应用使用的 prompt/skill Markdown 不视为普通文档。

前端通过 Vitest 的导入依赖图选择间接受影响测试，并逐个检查改动输入是否有相关测试。任一输入没有可靠映射时扩大到前端全部测试；发现过程出错则阻断，不能算作“没有测试”。测试自身改动也会选中自身。

后端不按文件名猜测覆盖范围。`scripts/ci/check_scope.py` 的 `BACKEND_MAP` 只登记经审查、使用 mock 且无需外部服务的回归套件，初始为 `ip_location_service.py → test_ip_location_service.py`。其余后端改动保守走完整检查。扩大映射需要核实调用方和测试隔离，并同步回归用例；映射或测试缺失回退完整检查。前后端常规改动混合时两端都运行；任一改动触发完整档则两端完整运行。主动完整检查仍包含已选中的映射测试，不会反而少测。

## 完整检查范围与隔离

- frontend：Node 22、`npm ci`、全部 Vitest 测试、TypeScript/Vite 构建。
- backend：Debian trixie/Python 3.12、非 root 私有检出，生成开发配置；校验原生包，在独立空白 PostgreSQL/pgvector 与 Redis 上重复核验 bootstrap，运行原生集成、既有后端定向回归、流水线保护测试、真实 API smoke 和 20 秒后台观测。不是整个后端测试集合，不验证真实外部模型/短信/OSS。

每个 job 是一次性环境，数据库和 Redis 不跨任务共享。只缓存 npm/pip 下载，不缓存 `.env`、数据库、虚拟环境或原始日志。后端报告仅回收安全阶段、耗时、退出码及允许的测试计数；原始日志不上传。报告和范围计划保留 14 天。前端上限 20 分钟、后端 30 分钟，另有阶段超时。冷启动、排队和下载会影响时长，不承诺固定时间。

历史数据见 [分档验证记录](../testing/scoped-checks-verification.md)。运行时提示和产品 Skill 的 Markdown 属于应用输入。

KIE 视频任务测试的 [kie_pg_root](../../backend/tests/test_kie_mcp_task_flow.py) 默认按测试模块创建仅监听本地套接字的临时 PostgreSQL 集群。模块结束即停库并移除临时目录。若通过 `KIE_FLOW_TEST_PG_ROOT` 复用调用方创建的隔离测试集群，清理由调用方负责。缺少 `initdb` 或 `pg_ctl` 时对应测试跳过，不能计为已验证。

## 本地只读影响分析（D2）

在可信工具版本所在的工作树运行。参数都用完整提交 SHA，基线必须是最终提交的祖先。分析器复用当前策略，对历史 Git 对象计算完整差异，不切换分支、不运行目标源码。以下命令可离线回放第一轮。

```sh
python3 scripts/ci/impact.py "$(git rev-parse 3c91407a)" "$(git rev-parse a813d3ab)"
```

- `plan.ci_shadow` 是现行可选检查的 shadow 计划，双端仍执行 CI full。GitHub 的后端 full 仅覆盖指定回归集。[本地默认任务发布](APPROVED_DELIVERY.md#本地测试记录) 在锁定候选上重新计算 advisory，复用 D1 测试入口验证及补测。
- `plan.advisory` 按端使用 D1 目录相对文件名。范围 `none` 表示无建议，`targeted-backend` 或 `targeted-frontend` 表示建议定向，单独的 `backend` 或 `frontend` 表示建议该端完整检查。完整检查时 `files` 仍只列可追踪关联，不能作为缩小范围的依据。分析不生成可复用记录，不读取外部计划或放行证明。
- `plan.platform_targets` 列出平台包版本。仅当候选含专项测试且在 `examples/skills/catalog/platform/KEY/REV/` 下整目录新增普通文件（`SKILL.md` 和受支持的 `assets/` 文本附件）时，该包才单独触发后端专项。修改旧包、删除、链接或未知文件仍按全局变更处理，其他代码差异独立评估。只读命令只分析 Git 差异，实际发布还会[合并显式目标并核对测试证据](APPROVED_DELIVERY.md#本地测试记录)。旧提交缺专项测试时，直接回放保留原全量范围。
- `direct` 包含改动测试自身、显式直接引用和已有映射。`files` 还包含传递关联。`evidence` 给出一条来源链或 Vitest 关联输入，`reasons` 说明扩大原因。Python 静态分析包含函数内导入、相对导入、常量动态导入、字符串补丁目标及测试之间的复用。按导入绑定、重导出别名、函数或类的实际引用继续传播。纯重导出不把同包兄弟模块都作为使用者。受影响的模块级 `__getattr__` 和装饰器可能提供其他导出，继续追踪该模块的所有消费者。删除仍被导入的变量或其他绑定可能导致整个调用模块无法加载，涉及包初始化时扩大后端范围。比较两侧的模块初始化语句，命中包级副作用、公共 conftest、改动动态加载器或无法定位加载器的测试时会扩大范围。服务内部文件名包含 contract 不再单独触发双端全量，公开协议路径、API 签名和响应模型、权限等风险仍可扩大双端。静态引用不证明运行时会执行特定分支。
- 后端 Python 改动时（包括可能被动态导入的测试文件），将未解析的动态导入调用方单独作为潜在影响来源。先追踪包含动态调用的函数、类和派生符号，排除仅导入无关常量的引用，再沿同一调用图寻找测试。模块级执行或符号不明时保留整个模块。按来源列出的 `precaution` 和去重后的 `additional_files` 不参与命中对照。定向建议使用 `suggested_files`，包含关联和额外文件。反射、运行时注册和跨进程传递无法靠这种静态方法穷尽。
- 前端需本地已有 TypeScript、Vitest 和 Node。只把 Git 快照的本地导入关系写入空临时目录，禁用目标配置，再用原有关联入口发现测试。静态导入、转出、字面量 import()、require()、Vitest importActual 和 importMock 共用 TypeScript 模块解析。测试本身或测试能引用的辅助模块出现计算路径、无法解析的本地代码加载时，扩大为前端完整检查。未改动且无测试引用的孤立模块不会单独触发扩大。非标准别名、运行时生成的加载器和插件生成依赖不能保证完整还原。缺依赖或发现失败时建议前端完整检查。
- 固定 JSON、CSS、SVG 和 PNG 数据引用不参与代码导入图。后端这类文件发生变化时，按前端 Git 快照中的实际静态引用核对相对路径。前端引用的后端数据会触发双端完整检查，未引用的数据沿用现有风险规则。
- 可追加 `--failures /path/to/names.txt`，每行一个仓库相对测试路径，可带 pytest 的 `::` 后缀。只提供测试名，不传日志。比较在计划生成后进行，按行计数，`comparison.direct_missed` 和 `missed` 分别报告直接清单和含传递引用清单缺失的文件。只验证文件覆盖，不能证明用例通过。对照不会改变指纹或授权。

## 文档影响与断链

[影响分析](../../scripts/ci/impact.py) 返回 `plan.documentation`，与完整基线、提交、树和策略一起进入计划指纹。开发阶段 [定向验证](../../scripts/ci/release_tests.py) 的 `develop` 还会对比 HEAD 与临时树，包含未跟踪的新文件，只输出诊断。提交后的完整任务差异可用上节命令换成实际基线和候选离线核对。发布不读取开发诊断作为证明，按 [受控入口](../../deploy/release.sh) 在锁内同步后对最终候选重新检查。

- `RELEASE_PLAN docs=review` 给出源路径、说明文件、行号和引用依据。`version` 指行号所在版本，优先使用候选，映射被删时仍可追溯基线。`updated` 仅表示文件有差异。按 [文档复核](COLLABORATION.md#文档复核) 判断语义，必要时修正原说明。没有提示也不能证明内容正确。
- `RELEASE_PLAN docs=errors` 给出 `document`、`line`、`target` 和原因。Git 识别改名时还给出 `moved_to`。`missing-entry` 表示必读入口丢失或误指，按 `version` 查原位置。链接文字可改，也可用实际引用的标签定义。图片、转义文本、孤立定义和代码样例不能充当入口。修正后重新形成候选，预检失败沿用发布失败处理。
- [检查器](../../scripts/ci/documentation.py) 的 `ENTRY_LINKS` 维护必读关系。其他现行指南由 [文档中心](../README.md) 的现行区直接链接选出。中心追溯区的链接指定档案和目录，明确列为现行的页面优先。中心自己的导航仍须有效。混合正文在历史段前独占一行写 `<!-- docs:history -->`，恢复现行范围时写 `<!-- docs:current -->`。已记载的旧目标移除时只提示追溯，档案中拟建文件的 `unverified-path` 提示核实。旧引用移入现行段、档案提升为指南时，重新核对新进入现行范围的引用。
- Markdown 目标按文档目录解析，链接显示文字不重复算路径。行内代码中以仓库目录开头的路径（例如 `./scripts/task-worktree.sh`）按仓库根解析，其他显式相对路径按文档目录解析。改名前后分别按当时目录核对，页内标题跟随本页。仅在移除、改名或标题消失时按目标名反查其他说明。无关的旧失效引用不阻断。
- 只读 Git 对象，不解析运行时提示、产品 Skill 正文或围栏示例，不访问外部网址。支持常用单行 Markdown，复杂排版、动态路径、符号语义和运行效果仍须人工或模型核对。文档识别不调整 CI 轻量档名单或本地应测集合。

离线回归可在仓库根运行 `python3.12 scripts/testing/test_documentation.py`。发布与复用的隔离用例见下节。

## D4 离线回放

运行 `python3.12 scripts/testing/test_release_package_baseline.py` 可在临时 Git 仓库验证平台包增量、显式目标、双端证据与中断恢复。该用例模拟测试执行，不安装生产包。

在有完整历史和项目 Vitest 依赖的检出中，用已安装 pytest 的 Python 3.12 运行 `python3.12 scripts/testing/test_impact.py`。若使用虚拟环境，将命令中的解释器换成该环境的 Python。缺少 pytest 时，消费者反例只校验计划，不执行基线和候选测试。用上文影响分析命令对相同基座和候选分别调用 18fbc95c 与当前版本的分析器。下表为实测文件数，静态关联与额外动态文件分列相加。整端模式下数量仅表示分析器找到的关联。

| 基座 → 候选 | 原范围 | 当前范围 |
| --- | --- | --- |
| 18fbc95c → bde0b7a2 | 双端完整，后端 561+2 | 前端免测，后端定向 428+3 |
| 3c91407a → a813d3ab | 后端完整 561+2 | 后端完整 391+3，初始化变化 |
| a813d3ab → 94fd9cc5 | 后端定向 71+4 | 后端定向 68+4 |
| 8fcba2e7^ → 8fcba2e7 | 后端定向 23+4 | 后端定向 18+4 |
| a07366d4^ → a07366d4 | 前端定向 4 | 前端定向 4 |

A1.1 的 431 个文件中，原完整 JUnit 摘要有 23 个整文件跳过，未收集 0。若提示相同且这些文件仍跳过，预计先测 23 个文件，再执行后端完整测试一次。没有重跑该项目的 18138 项或测量生产发布时间。原前端 162 秒为历史测试阶段耗时，并行后不能直接折算成发布节省时间。

离线回归使用 `bash scripts/testing/test_release_tests.sh`（本地 npm 缓存和可用 pytest）、`bash scripts/testing/test_development_evidence.sh /绝对路径/pytest-wheelhouse`（包含 pytest 及全部依赖的本地 wheel，并需已有项目 npm 缓存）、`python3.12 scripts/testing/test_release_environment.py` 和 `python3.12 scripts/testing/test_deploy_preflight.py`。覆盖实际入口、历史跳过探测、消费者故障、依赖缓存与生产写入前阻断。
