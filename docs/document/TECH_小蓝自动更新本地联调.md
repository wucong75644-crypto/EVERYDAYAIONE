# XL-01 自动更新 V1.0 · 仅本地

本地工作树 backend 下用项目 Python 3.12 虚拟环境执行 `python -m scripts.xl_update_lab`。本服务是独立 FastAPI 实验入口，不挂入网站 main，不连接网站数据库。仅绑定 127.0.0.1:18798，单进程。若端口占用，先核实原服务身份。不对公网转发。测试环境使用 SQLite 与本机测试 Ed25519 密钥，不可部署为生产服务。

## 本机后台

访问 http://127.0.0.1:18798/admin 。本机凭据位置为 `~/.local/share/xiaolan-update-lab/{editor,reviewer,owner}.token`，逐个按角色读取，勿复制到交接包或聊天。页面只在当前内存使用凭据。三个角色由同一系统用户持有，用来模拟权限边界，无真实人员身份隔离。测试库、安装包和密钥不在仓库内。丢失测试密钥时停止联调并协调重新固定公钥，不自动替换。

1. 使用 editor 读取记录，创建更高的三段版本并填写说明，可在提交前保存修改。每段 0 至 65535，无多余前导零。
2. 仅在隔离测试目录准备模拟文件。例如 `printf abc > EverydayAi-0.1.2-win32-x64.exe`。该文件不可执行。输入 `shasum -a 256 EverydayAi-0.1.2-win32-x64.exe` 所得小写摘要，上传后核对大小与摘要再提交。一次只接收 1 至 2147483648 字节，已上传不能覆盖。
3. reviewer 独立核对同一版本、说明及文件摘要，输入版本号和对应摘要后批准。批准本身不切换目录。
4. owner 核实目标版本和记录，显式确认发布到本机。检查 stable.json 和下载文件。旧版本进入 superseded，不能重新分发。输入当前版本和原因撤回后立即复查。已下载的副本不能远程消除，安装前须复读目录。再次测试请使用更高版本。
5. 刷新后重新读取历史，版本记录保留，界面展示最近 100 个审计事件。关闭服务用 Ctrl+C，重启复用原状态。

管理请求使用 Authorization Bearer。GET /admin/releases 读记录，POST 同路径创建版本，JSON 字段 version、notes。PUT /admin/releases/{version}/upload 以原始流上传，头 X-Filename、X-Sha256。POST /admin/releases/{version}/{action} 接受 JSON，edit 使用 notes，submit、publish 传空对象，approve 需 sha256，withdraw 需 reason。

## 状态与签名

[实验服务](../../backend/scripts/xl_update_lab.py) 和 [事务与签名](../../backend/scripts/xl_update_store.py) 通过单一 SQLite 写事务串行审批、发布、撤回和续签。初始和撤回均为签名 withdrawn。后台每 5 分钟及读取时检查，剩余不足或等于 48 小时时续至 72 小时，保留原发布时间、审批和文件。失败记录告警，剩余 12 小时内标记紧急。过期且无法续签时 503。测试见 [协议与并发检查](../../backend/tests/test_xl_update_lab.py)。

GET /xiaolan/releases/stable.json 返回标准 Base64 的 payload 和 signature。客户端直接对 payload 解码字节做 Ed25519 验签。GET /xiaolan/releases/{name} 仅提供当前已发布文件，均禁止缓存。测试环境为 HTTP 回环。生产须通过 HTTPS，禁止重定向和 SPA 回退。

## 正式环境

[网站单一负责人流程](TECH_小蓝发布中心与服务身份隔离.md)使用独立的正式公钥、授权和目录，实验环境禁止直接上线。
