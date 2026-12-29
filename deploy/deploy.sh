#!/bin/bash

###############################################################################
# 自动部署脚本 - EVERYDAYAIONE
# 用途：将前后端代码部署到阿里云ECS服务器
# 使用方法：./deploy/deploy.sh [选项]
# TASK_TEST_EVIDENCE=1
# TASK_DEPLOY_PROTOCOL=2
# TASK_RELEASE_COMPATIBILITY=1
# TASK_RELEASE_MAINTENANCE=1
# TASK_DEPLOY_RESULT_PROTOCOL=1
# TASK_DEPLOY_INVALIDATION_PROTOCOL=1
###############################################################################

set -e  # 遇到错误立即退出

# No remote writer has started during preflight. After mutation starts,
# all failures remain uncertain and the parent keeps the production lock.
deploy_phase=preflight
report_deploy_exit() {
    local exit_code=$?
    local result=uncertain
    if [[ "$exit_code" -eq 0 && "$deploy_phase" == completed ]]; then
        result=completed
    elif [[ "$exit_code" -ne 0 && "$deploy_phase" == preflight ]]; then
        result=preflight_failed
    fi
    if [[ -n "${EVERYDAYAI_DEPLOY_STATUS_FILE:-}" ]]; then
        printf '%s\n' "$result" > "$EVERYDAYAI_DEPLOY_STATUS_FILE" || true
    fi
}
trap report_deploy_exit EXIT


# 颜色输出
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

# 日志函数
log_info() {
    echo -e "${BLUE}[INFO]${NC} $1"
}

log_success() {
    echo -e "${GREEN}[SUCCESS]${NC} $1"
}

log_warning() {
    echo -e "${YELLOW}[WARNING]${NC} $1"
}

log_error() {
    echo -e "${RED}[ERROR]${NC} $1"
}

# 显示帮助信息
show_help() {
    cat << EOF
使用方法: $0 [选项]

选项:
    -h, --help              显示此帮助信息
    -s, --setup             首次部署，执行服务器初始化
    -f, --frontend-only     仅部署前端
    -b, --backend-only      仅部署后端
    --migration-file PATH   执行本次发布明确列出的正向 SQL 迁移（可重复）
    --skip-build           跳过构建步骤
    --skip-test            请求复用匹配的完整测试
    --enable-agent-task-execution 开启新编排入口，保持新增ERP写适配关闭

示例:
    $0 -s                   首次部署（包含服务器初始化）
    $0                      正常部署（前后端都部署）
    $0 -f                   仅部署前端
    $0 -b                   仅部署后端
EOF
}

# 检查配置文件
check_config() {
    if [ ! -f "deploy/config.env" ]; then
        log_error "配置文件 deploy/config.env 不存在"
        log_info "正在创建配置文件模板..."
        cat > deploy/config.env << 'EOF'
# 服务器配置
SERVER_HOST=your_server_ip_or_domain
SERVER_USER=root
SERVER_PORT=22

# 部署路径
REMOTE_APP_DIR=/var/www/everydayai
REMOTE_FRONTEND_DIR=/var/www/everydayai/frontend
REMOTE_BACKEND_DIR=/var/www/everydayai/backend

# 域名配置（用于Nginx和SSL）
DOMAIN=your_domain.com
EMAIL=your_email@example.com

# 服务配置
BACKEND_PORT=8000
FRONTEND_PORT=3000

# 数据库迁移（可选）
RUN_MIGRATIONS=true
EOF
        log_error "请编辑 deploy/config.env 填写服务器信息后重新运行"
        exit 1
    fi

    # 加载配置
    source deploy/config.env

    # 本地隔离工作树使用 Python 3.12 做构建和测试；远端 venv 单独固定为
    # Python 3.11。不要依赖机器上的 python3：macOS 可能指向 3.14，
    # 服务器系统 python3 可能仍是 3.6。
    EVERYDAYAI_PYTHON_BIN="${EVERYDAYAI_PYTHON_BIN:-python3.12}"
    EVERYDAYAI_REQUIRED_PYTHON="${EVERYDAYAI_REQUIRED_PYTHON:-3.12}"

    # 验证必填配置
    if [ "$SERVER_HOST" = "your_server_ip_or_domain" ]; then
        log_error "请在 deploy/config.env 中配置 SERVER_HOST"
        exit 1
    fi
}

validate_release_python() {
    if ! command -v "$EVERYDAYAI_PYTHON_BIN" >/dev/null 2>&1; then
        log_error "缺少统一发布解释器: $EVERYDAYAI_PYTHON_BIN（要求 Python $EVERYDAYAI_REQUIRED_PYTHON）"
        exit 1
    fi

    local actual_version
    actual_version=$("$EVERYDAYAI_PYTHON_BIN" -c \
        'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
    if [ "$actual_version" != "$EVERYDAYAI_REQUIRED_PYTHON" ]; then
        log_error "发布解释器版本不匹配: $actual_version（要求 Python $EVERYDAYAI_REQUIRED_PYTHON）"
        exit 1
    fi
    log_success "统一发布解释器: $EVERYDAYAI_PYTHON_BIN (Python $actual_version)"
}

# 检查必要工具
check_dependencies() {
    log_info "检查本地依赖..."

    local missing_deps=()

    if ! command -v rsync &> /dev/null; then
        missing_deps+=("rsync")
    fi

    if ! command -v ssh &> /dev/null; then
        missing_deps+=("ssh")
    fi

    if [ ${#missing_deps[@]} -gt 0 ]; then
        log_error "缺少必要工具: ${missing_deps[*]}"
        log_info "请先安装: brew install ${missing_deps[*]}"
        exit 1
    fi

    log_success "本地依赖检查完成"
}

# 测试SSH连接
test_ssh_connection() {
    log_info "测试SSH连接: ${SERVER_USER}@${SERVER_HOST}:${SERVER_PORT}..."

    if ssh -p ${SERVER_PORT} -o ConnectTimeout=30 -o BatchMode=yes ${SERVER_USER}@${SERVER_HOST} "echo 'SSH连接成功'" &> /dev/null; then
        log_success "SSH连接测试成功"
    else
        log_error "SSH连接失败，请检查："
        log_error "1. 服务器地址和端口是否正确"
        log_error "2. SSH密钥是否已配置（建议使用密钥认证）"
        log_error "3. 防火墙是否允许SSH连接"
        exit 1
    fi
}

# 在候选检出内并行安装所选端依赖
prepare_dependencies() {
    local scope=full
    [ "$FRONTEND_ONLY" != true ] || scope=frontend
    [ "$BACKEND_ONLY" != true ] || scope=backend
    "$EVERYDAYAI_PYTHON_BIN" scripts/ci/release_tests.py "$scope" prepare
}

build_frontend() {
    cd frontend
    # 构建
    log_info "执行前端构建..."
    npm run build

    if [ ! -d "dist" ]; then
        log_error "前端构建失败，dist 目录不存在"
        exit 1
    fi

    cd ..
    log_success "前端构建完成"
}

# 测试记录和开发快照使用同一发布解释器
run_release_tests() {
    local scope=full mode=run runner="${EVERYDAYAI_PYTHON_BIN:-python3}"
    [ "$FRONTEND_ONLY" != true ] || scope=frontend
    [ "$BACKEND_ONLY" != true ] || scope=backend
    [ "$SKIP_TEST" != true ] || mode=reuse
    if [[ "$scope" == full && "$mode" == run && "${EVERYDAYAI_RELEASE_MODE:-}" == preview && -n "${EVERYDAYAI_TEST_BASE:-}" ]]; then
        "$runner" scripts/ci/release_tests.py full auto --base "$EVERYDAYAI_TEST_BASE" --commit "$EVERYDAYAI_RELEASE_COMMIT"
    else
        "$runner" scripts/ci/release_tests.py "$scope" "$mode"
    fi
}

build_backend() {
    cd backend
    local venv_python="${PWD}/venv/bin/python"
    source venv/bin/activate
    # 语法检查
    log_info "Python语法检查..."
    "$venv_python" -m py_compile main.py || {
        log_error "Python语法检查失败"
        exit 1
    }

    deactivate
    cd ..
    log_success "后端构建检查完成"
}

# 同步前端文件到服务器
sync_frontend() {
    log_info "同步前端文件到服务器..."

    rsync -avz --delete \
        -e "ssh -p ${SERVER_PORT}" \
        --exclude 'node_modules' \
        --exclude '.env' \
        --exclude '.env.local' \
        frontend/dist/ \
        ${SERVER_USER}@${SERVER_HOST}:${REMOTE_FRONTEND_DIR}/

    log_success "前端文件同步完成"
}

# 同步后端文件到服务器
sync_backend() {
    log_info "同步后端文件到服务器..."

    # Preserve the receiving host ownership policy. Do not import workstation uid/gid.
    rsync -rlptDvz --delete \
        -e "ssh -p ${SERVER_PORT}" \
        --exclude 'venv' \
        --exclude '__pycache__' \
        --exclude '*.pyc' \
        --exclude '.env*' \
        --exclude '*.log' \
        --exclude '*.db' \
        --exclude '*.sqlite' \
        --exclude '*.sqlite3' \
        --exclude '.pytest_cache' \
        --exclude '.coverage' \
        --exclude 'coverage/' \
        --exclude 'tmp/' \
        --exclude 'outputs/' \
        --exclude 'scripts/xl_update_lab.*' \
        --exclude 'scripts/xl_update_store.py' \
        --exclude 'external/mediacrawler' \
        backend/ \
        ${SERVER_USER}@${SERVER_HOST}:${REMOTE_BACKEND_DIR}/

    # 同步部署配置（sandbox.cfg 等）
    rsync -rlptDvz \
        -e "ssh -p ${SERVER_PORT}" \
        --exclude '.env*' \
        --exclude 'config.env' \
        deploy/ \
        ${SERVER_USER}@${SERVER_HOST}:${REMOTE_BACKEND_DIR}/../deploy/

    log_success "后端文件同步完成"
}

# 执行 release.sh 已根据任务分支收集的数据库迁移。迁移账本按文件路径和
# checksum 去重：失败发布后的下一次发布会补跑遗漏迁移，已成功的不会重复执行。
prepare_scheduled_task_cutover() {
    local migration_file
    for migration_file in "${MIGRATION_FILES[@]}"; do
        if [[ "$migration_file" == backend/migrations/255_scheduled_task_schedule_intent.sql \
           || "$migration_file" == backend/migrations/264_scheduled_skill_snapshots.sql \
           || "$migration_file" == backend/migrations/295_scheduled_conditional_notifications.sql \
           || "$migration_file" == backend/migrations/403_detail_execution_guard.sql \
           || "$migration_file" == backend/migrations/404_detail_runtime_summary.sql ]]; then
            log_info "等待定时任务完成，并在任务写锁内停止旧进程后切换迁移..."
            remote_exec /var/www/everydayai/backend/venv/bin/python - "$EVERYDAYAI_RELEASE_LOCK_TOKEN" \
                < deploy/scheduled-task-drain.py
            return
        fi
    done
}

apply_migrations() {
    if [ "$RUN_MIGRATIONS" != true ]; then
        if [ ${#MIGRATION_FILES[@]} -gt 0 ]; then
            log_error "本次发布包含迁移，但 deploy/config.env 的 RUN_MIGRATIONS=false"
            exit 1
        fi
        log_info "未请求数据库迁移"
        return
    fi

    if [ ${#MIGRATION_FILES[@]} -eq 0 ]; then
        log_info "本次发布未包含数据库迁移"
        return
    fi

    log_info "执行本次发布明确列出的数据库迁移..."
    for migration_file in "${MIGRATION_FILES[@]}"; do
        case "$migration_file" in
            backend/migrations/*.sql)
                ;;
            *)
                log_error "非法迁移路径：$migration_file（必须位于 backend/migrations/）"
                exit 1
                ;;
        esac
        case "$migration_file" in
            backend/migrations/rollback/*)
                log_error "禁止自动执行 rollback 迁移：$migration_file"
                exit 1
                ;;
        esac
        if [[ "$migration_file" != backend/migrations/[0-9][0-9][0-9]_*.sql ]]; then
            log_error "迁移文件必须使用三位编号命名：$migration_file"
            exit 1
        fi
    done

    remote_exec bash -s -- "${MIGRATION_FILES[@]}" << 'ENDSSH'
        set -euo pipefail
        cd /var/www/everydayai
        ENV_FILE=/var/www/everydayai/backend/.env
        test -f "$ENV_FILE"
        set -a
        . "$ENV_FILE"
        set +a
        test -n "${DATABASE_URL:-}" || {
            echo "❌ .env 缺少 DATABASE_URL"
            exit 1
        }
        # 发布进程间使用同一把文件锁；随后数据库事务内仍取得 advisory lock。
        # 这样“检查迁移账本 → 执行迁移 → 写入账本”不会被并发发布穿插。
        exec 9>/tmp/everydayai-schema-migrations.lock
        flock -x 9
        migration_database=$(psql "$DATABASE_URL" -X -q -A -t -v ON_ERROR_STOP=1 \
            -c 'SELECT current_database();')
        if [ -z "$migration_database" ] || [[ "$migration_database" == *$'\n'* ]]; then
            echo "❌ 无法安全确定迁移目标数据库"
            exit 1
        fi
        psql "$DATABASE_URL" -X -v ON_ERROR_STOP=1 -c '
            CREATE TABLE IF NOT EXISTS public.deployment_schema_migrations (
                migration_path TEXT PRIMARY KEY,
                checksum TEXT NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            );
        '
        for migration_file in "$@"; do
            migration_path="/var/www/everydayai/$migration_file"
            test -f "$migration_path" || {
                echo "❌ 迁移文件不存在: $migration_path"
                exit 1
            }
            checksum=$(sha256sum "$migration_path" | awk '{print $1}')
            recorded=$(psql "$DATABASE_URL" -X -At -v ON_ERROR_STOP=1 \
                -c "SELECT checksum FROM public.deployment_schema_migrations WHERE migration_path = '$migration_file';")
            if [ -n "$recorded" ]; then
                [ "$recorded" = "$checksum" ] || {
                    echo "❌ 已应用迁移 checksum 不一致: $migration_file"
                    exit 1
                }
                echo "↷ 跳过已应用迁移: $migration_file"
                continue
            fi
            echo "▶ 应用迁移: $migration_file"
            sudo -n -u postgres psql -d "$migration_database" -X -v ON_ERROR_STOP=1 \
                -c "BEGIN; SELECT pg_advisory_xact_lock(hashtextextended('everydayai:migrations', 0)); SET LOCAL ROLE everydayai_owner;" \
                -f "$migration_path" \
                -c "RESET ROLE; INSERT INTO public.deployment_schema_migrations(migration_path, checksum) VALUES ('$migration_file', '$checksum'); COMMIT;"
            echo "✅ 迁移完成并已记录: $migration_file"
        done
ENDSSH
    log_success "数据库迁移完成"
}

require_controlled_release() {
    if [[ "${EVERYDAYAI_RELEASE_CONTEXT:-}" != release.sh || "${EVERYDAYAI_RELEASE_PROTOCOL:-}" != 2 || -z "${EVERYDAYAI_RELEASE_LOCK_TOKEN:-}" ]]; then
        log_error '必须通过具备生产协调保护的 deploy/release.sh 执行部署'
        exit 1
    fi
    # shellcheck source=deploy/release-coordination.sh
    source deploy/release-coordination.sh
    load_release_coordination_config deploy/config.env || exit 1
    release_lock_token=$EVERYDAYAI_RELEASE_LOCK_TOKEN
    release_remote_state assert || exit 1
}

# Personal Skills use the existing dedicated catalog NAS. Prepare its isolated
# writable child mount under the release lock; skip when the catalog is disabled.
prepare_skill_personal_mount() {
    log_info "准备 Skill 个人存储挂载..."
    remote_exec sudo bash -s < deploy/ensure-skill-personal-storage.sh
}

# 部署后端到服务器
configure_agent_task_execution() {
    [[ "$ENABLE_AGENT_TASK_EXECUTION" == true ]] || return 0
    log_info "开启新编排入口；新增 ERP 写适配继续关闭"
    printf '%s\n' '{"AGENT_TASK_EXECUTION_ENABLED":"true","AGENT_TASK_MODEL_DIRECTED_ENABLED":"true","AGENT_TASK_ERP_WRITE_ENABLED":"false"}' \
        | remote_exec /var/www/everydayai/backend/venv/bin/python \
            /var/www/everydayai/deploy/env-patch.py --lock-token "$EVERYDAYAI_RELEASE_LOCK_TOKEN"
}

deploy_backend() {
    log_info "在服务器上部署后端..."

    if [ "$ENABLE_KNOWLEDGE" = true ]; then
        remote_exec /var/www/everydayai/backend/venv/bin/python \
            /var/www/everydayai/deploy/enable-knowledge.py --lock-token "$EVERYDAYAI_RELEASE_LOCK_TOKEN"
    fi
    remote_exec bash << 'ENDSSH'
        set -e
        cd /var/www/everydayai/backend
        if ! command -v python3.11 >/dev/null 2>&1; then
            echo "❌ 服务器缺少统一发布解释器: python3.11"
            exit 1
        fi
        if [ ! -x "venv/bin/python" ]; then
            python3.11 -m venv venv
        fi
        actual_python=$(venv/bin/python -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
        if [ "$actual_python" != "3.11" ]; then
            echo "❌ 服务器虚拟环境版本不匹配: $actual_python（要求 Python 3.11）"
            exit 1
        fi
        if ! venv/bin/python -m pip install -q --retries 1 --timeout 15 -r requirements.txt; then
            echo "默认 Python 包镜像不可用，使用官方 PyPI 重试固定版本依赖"
            venv/bin/python -m pip install -q --index-url https://pypi.org/simple --retries 2 --timeout 30 -r requirements.txt
        fi
        if [ ! -f ".env" ]; then
            echo "❌ .env 文件不存在"
            exit 1
        fi
        if grep -Eq '^SKILL_CATALOG_ENABLED=(true|1)$' .env; then
            dropin_source="/var/www/everydayai/deploy/everydayai-backend-skill-authoring.conf"
            dropin_target="/etc/systemd/system/everydayai-backend.service.d/skill-authoring-write.conf"
            if [ ! -f "$dropin_source" ]; then
                echo "❌ 缺少版本化 Skill 存储权限配置"
                exit 1
            fi
            sudo install -D -m 0644 "$dropin_source" "$dropin_target"
            sudo systemctl daemon-reload
            effective_write_paths=$(sudo systemctl show everydayai-backend -p ReadWritePaths --value)
            effective_read_only_paths=$(sudo systemctl show everydayai-backend -p ReadOnlyPaths --value)
            case " $effective_read_only_paths " in
                *" /mnt/platform-skills "*) ;;
                *) echo "❌ everydayai-backend 未保留 Skill 存储根目录只读保护"; exit 1 ;;
            esac
            for path in /mnt/platform-skills/org /mnt/platform-skills/personal; do
                case " $effective_write_paths " in
                    *" $path "*) ;;
                    *) echo "❌ everydayai-backend 缺少 Skill 子目录写权限: $path"; exit 1 ;;
                esac
            done
        fi
        # Approved one-time channel configuration; preserves later operator changes.
        venv/bin/python /var/www/everydayai/deploy/enable-exa-search.py
        # The pinned XHS scan fix must be installed under the release lock.
        venv/bin/python /var/www/everydayai/deploy/xhs/install-login-fix.py
ENDSSH
    remote_exec /var/www/everydayai/backend/venv/bin/python \
        /var/www/everydayai/deploy/configure-kie-mcp.py --lock-token "$EVERYDAYAI_RELEASE_LOCK_TOKEN"
    configure_agent_task_execution
    release_maintenance start || exit 1
    if [[ "$ENABLE_OSS_INTERNAL" == true ]]; then
        remote_exec /var/www/everydayai/backend/venv/bin/python \
            /var/www/everydayai/deploy/enable-oss-internal.py --lock-token "$EVERYDAYAI_RELEASE_LOCK_TOKEN"
    fi
    remote_exec bash << 'ENDSSH'
        set -e
        cd /var/www/everydayai/backend
        services=(
            everydayai-backend
            everydayai-sync
            everydayai-wecom
            everydayai-conversation-actor
        )
        for service in "${services[@]}"; do
            if ! systemctl list-unit-files "${service}.service" --no-legend \
                | grep -q "^${service}.service"; then
                echo "❌ 缺少必需服务: ${service}.service"
                exit 1
            fi
            sudo systemctl restart "$service"
            sudo systemctl is-active --quiet "$service" || {
                sudo journalctl -u "$service" -n 50 --no-pager
                exit 1
            }
        done
        for attempt in $(seq 1 20); do
            if curl --fail --silent http://127.0.0.1:8000/api/health \
                | grep -q '"status":"ok"'; then
                break
            fi
            if [ "$attempt" -eq 20 ]; then
                echo "❌ 后端 readiness 超时"
                sudo journalctl -u everydayai-backend -n 80 --no-pager
                exit 1
            fi
            sleep 2
        done
        sudo journalctl -u everydayai-backend --since '30 seconds ago' \
            --no-pager | grep -q -E \
            'ErpSyncOrchestrator started|kuaimai_external_sync_loop started' && {
                echo "❌ backend 仍在启动 ERP 同步"
                exit 1
            }
        echo "✅ 后端四服务和 readiness 检查通过"
ENDSSH

    log_success "后端部署完成"
}

# 部署前端到服务器（重载Nginx）
deploy_frontend() {
    log_info "在服务器上部署前端..."

    remote_exec bash << 'ENDSSH'
        set -e

        echo "1. 检查前端文件"
        ls -lh /var/www/everydayai/frontend/

        echo "2. 测试Nginx配置"
        sudo nginx -t

        echo "3. 重载Nginx"
        sudo systemctl reload nginx

        echo "4. 检查Nginx状态"
        sudo systemctl status nginx --no-pager
ENDSSH

    log_success "前端部署完成"
}

# 首次部署 - 服务器初始化
setup_server() {
    log_info "开始首次部署服务器初始化..."

    # 上传初始化脚本和配置文件
    log_info "上传服务器配置文件..."
    scp -P ${SERVER_PORT} deploy/setup-server.sh ${SERVER_USER}@${SERVER_HOST}:/tmp/
    scp -P ${SERVER_PORT} deploy/nginx.conf ${SERVER_USER}@${SERVER_HOST}:/tmp/
    scp -P ${SERVER_PORT} deploy/everydayai-backend.service ${SERVER_USER}@${SERVER_HOST}:/tmp/
    scp -P ${SERVER_PORT} deploy/everydayai-sync.service ${SERVER_USER}@${SERVER_HOST}:/tmp/

    # 在服务器上执行初始化
    log_info "在服务器上执行初始化脚本..."
    remote_exec bash << ENDSSH
        chmod +x /tmp/setup-server.sh
        sudo /tmp/setup-server.sh ${DOMAIN} ${EMAIL} ${BACKEND_PORT}
ENDSSH

    log_success "服务器初始化完成"
}

# 显示部署状态
show_status() {
    log_info "检查部署状态..."

    remote_exec bash << 'ENDSSH'
        echo "========== 服务状态 =========="

        echo -e "\n【后端服务】"
        sudo systemctl status everydayai-backend --no-pager | head -n 10

        echo -e "\n【同步服务】"
        if systemctl is-enabled everydayai-sync &>/dev/null; then
            sudo systemctl status everydayai-sync --no-pager | head -n 10
        else
            echo "（未安装）"
        fi

        echo -e "\n【企微与 Actor】"
        sudo systemctl status everydayai-wecom --no-pager | head -n 10
        sudo systemctl status everydayai-conversation-actor --no-pager | head -n 10

        echo -e "\n【Nginx服务】"
        sudo systemctl status nginx --no-pager | head -n 10

        echo -e "\n【磁盘使用】"
        df -h /var/www/everydayai

        echo -e "\n【最近日志】"
        echo "后端日志（最后10行）:"
        sudo journalctl -u everydayai-backend -n 10 --no-pager
        if systemctl is-enabled everydayai-sync &>/dev/null; then
            echo -e "\n同步日志（最后10行）:"
            sudo journalctl -u everydayai-sync -n 10 --no-pager
        fi
ENDSSH

    log_success "状态检查完成"
}

# 主函数
main() {
    local compatibility_args=("$@")
    echo -e "${GREEN}"
    cat << 'EOF'
╔═══════════════════════════════════════════════╗
║   EVERYDAYAIONE 自动部署脚本                 ║
║   前后端分离 + Nginx + Systemd + SSL         ║
╚═══════════════════════════════════════════════╝
EOF
    echo -e "${NC}"

    # 解析命令行参数
    SETUP_MODE=false
    FRONTEND_ONLY=false
    BACKEND_ONLY=false
    SKIP_BUILD=false
    SKIP_TEST=false
    ENABLE_KNOWLEDGE=false
    ENABLE_AGENT_TASK_EXECUTION=false
    ENABLE_OSS_INTERNAL=false
    MIGRATION_FILES=()

    while [[ $# -gt 0 ]]; do
        case $1 in
            -h|--help)
                show_help
                exit 0
                ;;
            -s|--setup)
                SETUP_MODE=true
                shift
                ;;
            -f|--frontend-only)
                FRONTEND_ONLY=true
                shift
                ;;
            -b|--backend-only)
                BACKEND_ONLY=true
                shift
                ;;
            --migration-file)
                if [ $# -lt 2 ]; then
                    log_error "--migration-file 缺少参数"
                    exit 1
                fi
                MIGRATION_FILES+=("$2")
                shift 2
                ;;
            --skip-build)
                SKIP_BUILD=true
                shift
                ;;
            --enable-oss-internal)
                ENABLE_OSS_INTERNAL=true; shift ;;
            --enable-knowledge)
                ENABLE_KNOWLEDGE=true
                shift
                ;;
            --enable-agent-task-execution)
                ENABLE_AGENT_TASK_EXECUTION=true
                shift
                ;;
            --skip-test)
                SKIP_TEST=true
                shift
                ;;
            *)
                log_error "未知选项: $1"
                show_help
                exit 1
                ;;
        esac
    done

    if [ "$FRONTEND_ONLY" = true ] && [ ${#MIGRATION_FILES[@]} -gt 0 ]; then
        log_error "--frontend-only 不能执行数据库迁移"
        exit 1
    fi

    echo "DEPLOY_STAGE stage=preflight"
    if [[ "$ENABLE_AGENT_TASK_EXECUTION" == true && "$FRONTEND_ONLY" == true ]]; then
        log_error "--enable-agent-task-execution 需要后端发布"
        exit 1
    fi
    [[ "$ENABLE_OSS_INTERNAL" == false || "$FRONTEND_ONLY" == false ]] || { log_error "内网上传需要后端发布"; exit 1; }
    # 检查配置和依赖
    check_config
    if [[ -n "${XL_INITIAL_OWNER_DIGEST:-}" ]]; then
        log_error "本次维护窗口不允许搭载小蓝初始化或重配"
        exit 1
    fi
    require_controlled_release
    check_dependencies
    if [ "$FRONTEND_ONLY" != true ]; then
        validate_release_python
    fi
    test_ssh_connection

    # Compare with independently verified production identity before any sync.
    remote_exec /var/www/everydayai/backend/venv/bin/python - \
        < deploy/verify-production-database.py
    if [ "$RUN_MIGRATIONS" = true ] && [ ${#MIGRATION_FILES[@]} -gt 0 ]; then
        log_info "核验本地迁移执行账号与生产数据库身份..."
        remote_exec /var/www/everydayai/backend/venv/bin/python - \
            < deploy/verify_migration_executor.py
    fi

    echo "DEPLOY_STAGE stage=tests_and_build"
    [ "$SKIP_BUILD" != true ] || exit 1
    if [[ "${EVERYDAYAI_DELIVERY_PATH:?}" == prepare ]]; then
        export PYTHONDONTWRITEBYTECODE=1
        source "${EVERYDAYAI_RELEASE_CALLER:?}/deploy/release-compatibility.sh" || exit 1
        [[ "$(release_first_config)" == "${EVERYDAYAI_FIRST_PIN:?}" ]] || exit 1
        [[ "$(release_first_request before "${compatibility_args[@]}")" == "${EVERYDAYAI_FIRST_REQUEST:?}" ]] || exit 1
        [[ "$EVERYDAYAI_RELEASE_MODE" == preview && "$FRONTEND_ONLY" == false && "$BACKEND_ONLY" == false &&
           "$SKIP_TEST" == false && -z "${EVERYDAYAI_TEST_BASE:-}" && "$EVERYDAYAI_RELEASE_C1_FULL" == true ]] || exit 1
    fi
    prepare_dependencies
    run_release_tests
    # Complete all selected local tests/builds before any production mutation.
    if [ "$BACKEND_ONLY" != true ]; then
        build_frontend
    fi
    if [ "$FRONTEND_ONLY" != true ]; then
        build_backend
    fi
    if [[ "$EVERYDAYAI_DELIVERY_PATH" == prepare ]]; then
        local cached
        cached=$(find deploy \( -name __pycache__ -o -name '*.pyc' -o -name '*.pyo' \) -print) || exit 1
        [[ -z "$cached" ]] || { log_error "首次维护构建含 deploy Python 缓存，停止发布并保留原锁"; exit 1; }
        release_first_gate "${compatibility_args[@]}" || exit 1
    else
        source "${EVERYDAYAI_RELEASE_CALLER:?}/deploy/release-compatibility.sh" || exit 1
    fi
    release_compatibility_final "${compatibility_args[@]}" || {
        log_error "C1 最终复核失败，保留当前应用"
        exit 1
    }
    case "${EVERYDAYAI_DELIVERY_PATH:?}" in
        compatible)
            # Do not invalidate, drain, migrate or overwrite the running tree.
            release_online warm || exit 1
            deploy_phase=completed
            return 0 ;;
        prepare)
            # Register the window before any stop. Keep the existing marker
            # until the controller confirms empty processes, pools and queues.
            deploy_phase=remote_mutation
            echo "DEPLOY_STAGE stage=first_maintenance"
            release_online first || exit 1 ;;
        *) exit 1 ;;
    esac
    echo "DEPLOY_STAGE stage=remote_mutation"
    deploy_phase=remote_mutation
    if [[ "$EVERYDAYAI_RELEASE_MODE" == preview ]]; then
        bound_request=$(printf %s "$maintenance_request" | python3 -I -c 'import base64,sys; print(base64.b64encode(sys.stdin.buffer.read()).decode())') || exit 1
        remote_exec /var/www/everydayai/backend/venv/bin/python - --operation mutation "$release_lock_token" \
            "$EVERYDAYAI_RELEASE_COMMIT" "$EVERYDAYAI_RELEASE_SOURCE" "$bound_request" \
            < "$EVERYDAYAI_RELEASE_CALLER/deploy/recover-release.py" || exit 1
    fi
    release_remote_state invalidate || exit 1
    release_maintenance drain || exit 1
    # Drain may take time. Do not send artifacts that drifted during it.
    approved_request=$maintenance_request
    release_maintenance_manifest "${compatibility_args[@]}" || exit 1
    [[ "$maintenance_request" == "$approved_request" ]] || exit 1
    if [ "$SETUP_MODE" = true ]; then
        setup_server
    fi
    if [ "$BACKEND_ONLY" != true ]; then
        echo "DEPLOY_STAGE stage=frontend_sync"
        sync_frontend
        deploy_frontend
    fi
    if [ "$FRONTEND_ONLY" != true ]; then
        prepare_scheduled_task_cutover
        prepare_skill_personal_mount
        echo "DEPLOY_STAGE stage=backend_sync"
        sync_backend
        echo "DEPLOY_STAGE stage=database_migrations"
        apply_migrations
        echo "DEPLOY_STAGE stage=services_and_readiness"
        deploy_backend
        # After readiness, within the verified production release lock only.
        if [[ -n "${XL_INITIAL_OWNER_DIGEST:-}" && "$FRONTEND_ONLY" != true && "$BACKEND_ONLY" != true ]]; then
            [[ "$XL_INITIAL_OWNER_DIGEST" =~ ^[a-f0-9]{64}$ || "$XL_INITIAL_OWNER_DIGEST" == existing ]] || return 1
            remote_exec /var/www/everydayai/backend/venv/bin/python -IB \
                /var/www/everydayai/deploy/xiaolan/provision.py \
                "$EVERYDAYAI_RELEASE_LOCK_TOKEN" "${XL_INITIAL_OWNER_DIGEST:-existing}"
        fi
    fi

    # 显示状态
    show_status

    # The parent release.sh establishes provenance only after this entire
    # executor has completed successfully, while retaining the production lock.

    echo "DEPLOY_STAGE stage=completed"
    deploy_phase=completed
    # 完成提示
    echo ""
    log_success "========== 部署完成 =========="
    if [[ -n "${DOMAIN:-}" ]]; then
        log_info "前端访问地址: https://${DOMAIN}"
        log_info "后端API地址: https://${DOMAIN}/api"
        log_info "查看实时日志: ssh ${SERVER_USER}@${SERVER_HOST} -p ${SERVER_PORT} 'sudo journalctl -u everydayai-backend -f'"
    fi
    echo ""
}

# 执行主函数
main "$@"
