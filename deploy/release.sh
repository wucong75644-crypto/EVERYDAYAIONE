#!/usr/bin/env bash

# 受控发布入口。
# 部署前同步任务分支。验收时核实远端合并，再快进本机主目录、同步基座并关闭任务。
# TASK_RELEASE_PROTOCOL=2

set +x
set -euo pipefail
# Keep the vault value out of Git, build and test child environments.
export -n CODEX_CLOUD_SSH_KEY
cloud=false

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'

fail() {
    echo -e "${RED}[RELEASE_ERROR]${NC} $1" >&2
    exit 1
}

info() {
    echo -e "${GREEN}[RELEASE]${NC} $1"
}

usage() {
    cat <<'EOF'
用法：
  ./deploy/release.sh --message "type: description" --file path/to/file [--file ...]
  ./deploy/release.sh --message "type: description" --source-only-file backend/migrations/NNN_name.sql
  ./deploy/release.sh --message "type: description" --file path/to/file --migration-file backend/migrations/NNN_name.sql
  ./deploy/release.sh --message "type: description" --file-list /tmp/release-files.txt
  ./deploy/release.sh --deploy-task <commit-sha> [--migration-file backend/migrations/NNN_name.sql]
  ./deploy/release.sh --recover-lock <old-owner> --failed-commit <full-sha> [--before-attempt-docs | --repair-probe-416]
  ./deploy/release.sh --resume-cutover <old-owner> <full-sha>
  ./deploy/release.sh --accept-and-close
  ./deploy/release.sh --deploy-main <commit-sha>
  ./deploy/release.sh --rollback <commit-sha>

选项：
  --message MSG          本次任务提交信息（提交部署必填）
  --file PATH            明确纳入本次提交的文件，可重复
  --source-only-file PATH 纳入提交但本次不执行的正向 SQL 迁移，可重复
  --file-list PATH       从本地清单逐行读取发布文件
  --migration-file PATH  明确执行目标提交中已有的正向 SQL 迁移，可重复
  --deploy-task SHA      同步最新 main 后重新部署当前任务分支上的确定提交；可显式补执行该提交内的正向迁移
  --reviewed-sha SHA     CI已检查并审批的精确任务提交；禁止自动合入main，拒绝覆盖其他待验收任务
  --accept-and-close     核验生产候选、合入 main、快进本地主目录、同步基座并清理，不部署
  --deploy-main SHA      从已合并到 origin/main 的确定提交部署
  --frontend-only        仅部署前端
  --backend-only         仅部署后端
  --enable-oss-internal  启用杭州 OSS 内网上传及精确防火墙返回规则
  --enable-knowledge     安装知识解析依赖并启用自动整理及历史回填（包含后端发布）
  --enable-agent-task-execution 开启新编排入口，保持新增ERP写适配关闭
  --chat-image-skill-target PATH 从本地清单更新指定个人编排 Skill（包含后端发布）
  --publish-reference-prompts-skill 发布并启用已确认的参考图提示词 v5（沿用原组织分配）
  --publish-platform-skill KEY/REV SHA256 可重复指定不同平台包，沿用已有分配（完整任务发布）
  --inherit-platform-skill-scope KEY 显式沿用旧平台包的全局范围，仅限无分配的新目标
  --full-test            强制重新执行发布端全量测试
  --skip-test            请求复用匹配的完整测试，未命中照常测试；保留构建/迁移/健康检查
  --rollback SHA         从 origin/main 历史中的提交回滚应用版本，不回滚数据库迁移
  --cloud                从个人云端任务工作树受控发布或验收，使用临时 SSH 配置
  -h, --help             显示帮助
EOF
}

repo_root=$(git rev-parse --show-toplevel 2>/dev/null) \
    || fail "当前目录不在 Git 仓库内"
main_repo_root=$(git -C "$repo_root" worktree list --porcelain \
    | awk '/^worktree / && !found {sub(/^worktree /, ""); print; found=1}')
[[ -n "$main_repo_root" ]] || fail "无法确定仓库主工作树"
cd "$repo_root"

before_attempt_docs=false
repair416=false
recover_owner=''
failed_commit=''
message=''
rollback_sha=''
deploy_task_sha=''
deploy_main_sha=''
reviewed_sha=''
accept_and_close=false
frontend_only=false
backend_only=false
full_test=false
release_test_base=
skip_test=false
enable_knowledge=false
enable_agent_task_execution=false
enable_oss_internal=false
chat_image_skill_target=''
publish_reference_prompts_skill=false
platform_skill_target=''
platform_skill_manifest=''
declare -a platform_skill_targets=()
declare -a platform_skill_hashes=()
platform_skill_scope_source=''
declare -a task_files=()
declare -a source_only_files=()
declare -a migration_files=()

resume_owner=''
resume_nonce=''
if [[ "${1:-}" == --resume-cutover ]]; then
    [[ $# == 3 && "$2" =~ ^[0-9]{14}-[0-9]+-[0-9]+-[0-9]+$ && "$3" =~ ^[0-9a-f]{40}$ ]] ||
        fail "仅接受原停机锁及原完整提交"
    resume_owner=$2
    set -- --deploy-task "$3"
fi
while [[ $# -gt 0 ]]; do
    case "$1" in
        --before-attempt-docs)
            before_attempt_docs=true; shift ;;
        --repair-probe-416) repair416=true; shift ;;
        --recover-lock)
            [[ $# -ge 2 ]] || fail "--recover-lock 缺少原锁所有者"
            recover_owner=$2; shift 2 ;;
        --failed-commit)
            [[ $# -ge 2 ]] || fail "--failed-commit 缺少完整SHA"
            failed_commit=$2; shift 2 ;;
        --message)
            [[ $# -ge 2 ]] || fail "--message 缺少参数"
            message=$2
            shift 2
            ;;
        --file)
            [[ $# -ge 2 ]] || fail "--file 缺少参数"
            task_files+=("$2")
            shift 2
            ;;
        --source-only-file)
            [[ $# -ge 2 ]] || fail "--source-only-file 缺少参数"
            source_only_files+=("$2")
            shift 2
            ;;
        --file-list)
            [[ $# -ge 2 ]] || fail "--file-list 缺少参数"
            [[ -f "$2" ]] || fail "发布文件清单不存在：$2"
            while IFS= read -r path; do
                [[ -n "$path" ]] && task_files+=("$path")
            done < "$2"
            shift 2
            ;;
        --migration-file)
            [[ $# -ge 2 ]] || fail "--migration-file 缺少参数"
            migration_files+=("$2")
            shift 2
            ;;
        --frontend-only)
            frontend_only=true
            shift
            ;;
        --backend-only)
            backend_only=true
            shift
            ;;
        --enable-oss-internal)
            enable_oss_internal=true; shift ;;
        --enable-knowledge)
            enable_knowledge=true; shift ;;
        --enable-agent-task-execution)
            enable_agent_task_execution=true; shift ;;
        --inherit-platform-skill-scope)
            [[ $# -ge 2 && -z "$platform_skill_scope_source" && "$2" =~ ^[a-z][a-z0-9_-]{0,63}$ ]] \
                || fail "仅接受一个原平台 Skill KEY"
            platform_skill_scope_source=$2
            shift 2
            ;;
        --publish-platform-skill)
            [[ $# -ge 3 &&
               "$2" =~ ^[a-z][a-z0-9_-]{0,63}/[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ &&
               "$3" =~ ^[0-9a-f]{64}$ ]] || fail "每项仅接受一个平台 Skill 的 KEY/REV 和完整 SHA256"
            for prior in "${platform_skill_targets[@]-}"; do
                [[ "${prior%/*}" != "${2%/*}" ]] || fail "每个键仅接受一个平台 Skill 修订"
            done
            platform_skill_targets+=("$2")
            platform_skill_hashes+=("$3")
            platform_skill_target=$2
            if [[ -n "$platform_skill_manifest" ]]; then
                platform_skill_manifest+=$'\n'
            fi
            platform_skill_manifest+="$2 $3"
            shift 3
            ;;
        --publish-reference-prompts-skill)
            publish_reference_prompts_skill=true; shift ;;
        --publish-chat-image-platform-skill)
            fail "官方聊天图片编排已下线，图片执行使用通用链路"
            ;;
        --chat-image-skill-target)
            [[ $# -ge 2 && -f "$2" ]] || fail "缺少个人编排 Skill 目标清单"
            chat_image_skill_target=$(cd "$(dirname "$2")" && pwd)/$(basename "$2")
            shift 2
            ;;
        --full-test)
            full_test=true
            shift
            ;;
        --skip-test)
            skip_test=true
            shift
            ;;
        --rollback)
            [[ $# -ge 2 ]] || fail "--rollback 缺少提交 SHA"
            rollback_sha=$2
            shift 2
            ;;
        --deploy-task)
            [[ $# -ge 2 ]] || fail "--deploy-task 缺少提交 SHA"
            deploy_task_sha=$2
            shift 2
            ;;
        --reviewed-sha)
            [[ $# -ge 2 ]] || fail "--reviewed-sha 缺少提交 SHA"
            reviewed_sha=$2
            shift 2
            ;;
        --deploy-main)
            [[ $# -ge 2 ]] || fail "--deploy-main 缺少提交 SHA"
            deploy_main_sha=$2
            shift 2
            ;;
        --accept-and-close)
            accept_and_close=true
            shift
            ;;
        --cloud) cloud=true; shift ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            fail "未知参数：$1"
            ;;
    esac
done

if [[ -n "$platform_skill_scope_source" ]]; then
    [[ ${#platform_skill_targets[@]} == 1 && "${platform_skill_target%/*}" != "$platform_skill_scope_source" ]] \
        || fail "原平台 Skill 范围必须与另一个明确的发布目标同时指定"
fi

if [[ -n "$platform_skill_target" ]]; then
    [[ "$frontend_only" == false && "$backend_only" == false && "$skip_test" == false &&
       "$accept_and_close" == false && -z "$rollback_sha$recover_owner$deploy_main_sha" &&
       "$publish_reference_prompts_skill" == false && -z "$chat_image_skill_target" ]] \
        || fail "--publish-platform-skill 只用于完整任务发布，不可跳测或混用其他 Skill 发布入口"
fi

if [[ "$publish_reference_prompts_skill" == true ]]; then
    [[ "$frontend_only" == false && "$accept_and_close" == false && -z "$rollback_sha" && -z "$recover_owner" && -z "$deploy_main_sha" ]] \
        || fail "--publish-reference-prompts-skill 只用于包含后端的正常任务发布"
fi

if [[ -n "$chat_image_skill_target" ]]; then
    [[ "$frontend_only" == false && "$accept_and_close" == false && -z "$rollback_sha" && -z "$recover_owner" ]] \
        || fail "--chat-image-skill-target 只用于包含后端的正常发布"
fi

if [[ "$enable_knowledge" == true ]]; then
    [[ "$frontend_only" == false && "$accept_and_close" == false && -z "$rollback_sha" && -z "$recover_owner" ]] \
        || fail "--enable-knowledge 只用于包含后端的正常发布"
fi
if [[ "$enable_agent_task_execution" == true ]]; then
    [[ "$frontend_only" == false && "$accept_and_close" == false && -z "$rollback_sha" && -z "$recover_owner" ]] \
        || fail "--enable-agent-task-execution 只用于包含后端的正常发布"
fi

if [[ "$enable_oss_internal" == true ]]; then
    [[ "$frontend_only" == false && "$accept_and_close" == false && -z "$rollback_sha" && -z "$recover_owner" && -z "$deploy_main_sha" ]] || fail "--enable-oss-internal 只用于包含后端的任务发布"
fi
if [[ "$before_attempt_docs" == true && -z "$recover_owner" ]]; then
    fail "--before-attempt-docs 仅限显式恢复原锁"
fi
release_config="$repo_root/deploy/config.env"
cloud_dir=''
cleanup_cloud() {
    if [[ -n "$cloud_dir" ]]; then
        rm -rf -- "$cloud_dir"
    fi
}
if [[ "$cloud" == true ]]; then
    [[ "${GITHUB_ACTIONS:-}" != true && -z "$recover_owner$rollback_sha$deploy_main_sha" ]] \
        || fail "云端仅支持个人任务发布和验收"
    [[ "$repo_root" != "$main_repo_root" && "$(git branch --show-current)" == codex/task/* ]] \
        || fail "云端发布需要独立任务工作树"
    [[ -n "${CODEX_CLOUD_SSH_KEY:-}" && -n "${EVERYDAYAI_PROD_KNOWN_HOST:-}" ]] \
        || fail "缺少云端 SSH 密钥或服务器公钥记录"
    if [[ "$accept_and_close" == false ]]; then
        command -v rsync >/dev/null || fail "云端发布需要 rsync"
    fi
    cloud_dir=$(mktemp -d /tmp/everydayai-cloud.XXXXXXXX)
    trap cleanup_cloud EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    trap 'exit 129' HUP
    printf '%s' "$CODEX_CLOUD_SSH_KEY" | python3 -I "$repo_root/deploy/cloud_transport.py" "$cloud_dir" \
        || fail "云端 SSH 初始化失败"
    unset CODEX_CLOUD_SSH_KEY EVERYDAYAI_PROD_KNOWN_HOST
    export PATH="$cloud_dir/bin:$PATH"
    release_config="$cloud_dir/config.env"
elif [[ ! -f "$repo_root/deploy/config.env" && -f "$main_repo_root/deploy/config.env" ]]; then
    cp "$main_repo_root/deploy/config.env" "$repo_root/deploy/config.env"
    chmod 600 "$repo_root/deploy/config.env"
fi
[[ "$full_test" == false || "$skip_test" == false ]] || fail "--full-test 与 --skip-test 互斥"

if [[ "$repair416" == true ]]; then
    [[ -n "$recover_owner" && "$before_attempt_docs" == false ]] || fail "探针修复只可用于原锁恢复"
fi
if [[ -n "$recover_owner" ]]; then
    [[ "$recover_owner" =~ ^[A-Za-z0-9-]+$ && "$failed_commit" =~ ^[0-9a-f]{40}$ ]] || fail "恢复要求原锁所有者和完整失败提交"
    set +u
    [[ -z "$message$rollback_sha$deploy_task_sha$deploy_main_sha$reviewed_sha" && "$accept_and_close" == false && ${#task_files[@]} -eq 0 && ${#source_only_files[@]} -eq 0 && ${#migration_files[@]} -eq 0 && "$frontend_only" == false && "$backend_only" == false && "$skip_test" == false && "$full_test" == false ]] || fail "恢复必须独立执行，不与部署混用"
    set -u
    branch=$(git symbolic-ref --quiet --short HEAD) || fail "恢复必须在原任务分支"
    [[ "$branch" =~ ^codex/task/[A-Za-z0-9_.-]+$ ]] || fail "恢复必须在原任务分支"
    git merge-base --is-ancestor "$failed_commit" HEAD || fail "失败提交不属于当前任务"
    source "$repo_root/deploy/release-coordination.sh"
    load_release_coordination_config "$repo_root/deploy/config.env" || fail "恢复配置缺失"
    release_lock_token=$recover_owner
    previous_commit=$(release_remote_state read 2>/dev/null || true)
    evidence_args=("$repo_root" "$recover_owner" "$failed_commit" "$previous_commit")
    if [[ "$before_attempt_docs" == true ]]; then
        previous_source=$(release_remote_state read-source) || fail "缺少生产来源，保留锁"
        [[ "$previous_source" =~ ^codex/task/[A-Za-z0-9_.-]+$ ]] || fail "生产来源异常"
        git fetch origin "refs/heads/main:refs/remotes/origin/main" \
            "refs/heads/$branch:refs/remotes/origin/$branch" \
            "refs/heads/$previous_source:refs/remotes/origin/$previous_source" || fail "无法核验远程任务及基座"
        evidence_args+=(--before-attempt "$previous_source")
    fi
    if [[ "$repair416" == true ]]; then
        evidence_args+=(--repair-probe-416)
    fi
    manifest=$(python3 "$repo_root/deploy/recovery-evidence.py" "${evidence_args[@]}") \
        || fail "无法核验失败候选及发布前阶段证据"
    if [[ "$repair416" == true ]]; then
        remote_exec /var/www/everydayai/backend/venv/bin/python - --repair-probe-416 "$recover_owner" "$failed_commit" "$branch" "$manifest" < "$repo_root/deploy/recover-release.py"
        exit $?
    fi
    remote_exec /var/www/everydayai/backend/venv/bin/python - "$recover_owner" "$failed_commit" "$branch" "$manifest" \
        < "$repo_root/deploy/recover-release.py"
    exit $?
fi
[[ -z "$failed_commit" ]] || fail "--failed-commit 必须与 --recover-lock 配合"
# Retain one local production route, including historical task CLIs.
[[ "${GITHUB_ACTIONS:-}" != true ]] || fail "GitHub Actions 不允许执行生产发布"

if [[ -n "$reviewed_sha" ]]; then
    [[ "$reviewed_sha" =~ ^[0-9a-f]{40}$ && -n "$deploy_task_sha" ]] \
        || fail "--reviewed-sha 仅用于完整SHA的 --deploy-task"
    [[ "$frontend_only" == false && "$backend_only" == false ]] \
        || fail "已审批候选必须完整发布，不能部分覆盖"
fi

[[ "$frontend_only" == true && "$backend_only" == true ]] \
    && fail "--frontend-only 与 --backend-only 不能同时使用"

target_count=0
[[ -n "$rollback_sha" ]] && ((target_count += 1))
[[ -n "$deploy_task_sha" ]] && ((target_count += 1))
[[ -n "$deploy_main_sha" ]] && ((target_count += 1))
[[ "$accept_and_close" == true ]] && ((target_count += 1))
[[ "$target_count" -le 1 ]] \
    || fail "--rollback、--deploy-task、--deploy-main 与 --accept-and-close 只能指定一个"

set +u
if [[ "$accept_and_close" == true ]]; then
    [[ -z "$message" && ${#task_files[@]} -eq 0 && ${#source_only_files[@]} -eq 0 && ${#migration_files[@]} -eq 0 && "$frontend_only" == false && "$backend_only" == false && "$skip_test" == false && "$full_test" == false ]] \
        || fail "--accept-and-close 不接受提交文件或部署范围参数"
elif [[ -n "$deploy_task_sha" || -n "$deploy_main_sha" ]]; then
    [[ -z "$message" && ${#task_files[@]} -eq 0 && ${#source_only_files[@]} -eq 0 ]] \
        || fail "指定部署目标时不能同时提交新文件"
elif [[ -n "$rollback_sha" ]]; then
    [[ -z "$message" && ${#task_files[@]} -eq 0 && ${#source_only_files[@]} -eq 0 && ${#migration_files[@]} -eq 0 ]] \
        || fail "回滚目标不能同时提交新文件或执行迁移"
else
    [[ -n "$message" ]] || fail "提交部署必须提供 --message"
    [[ $((${#task_files[@]} + ${#source_only_files[@]})) -gt 0 ]] || fail "提交部署必须至少提供一个 --file 或 --source-only-file"
fi
set -u
set +u
for path in "${source_only_files[@]}"; do
    [[ "$path" != /* && "$path" != ../* && "$path" != */../* && "$path" != .git/* ]] \
        || fail "非法发布路径：$path"
    [[ "$path" == backend/migrations/[0-9][0-9][0-9]_*.sql ]] \
        || fail "--source-only-file 只能用于三位编号正向迁移：$path"
done
set -u

set +u
for path in "${task_files[@]}" "${source_only_files[@]}"; do
    [[ "$path" != /* && "$path" != ../* && "$path" != */../* && "$path" != .git/* ]] \
        || fail "非法发布路径：$path"
    [[ "$path" != .env* && "$path" != */.env* && "$path" != .cursor/* && "$path" != .codex/* ]] \
        || fail "发布禁止路径：$path"
done
set -u
set +u
for path in "${migration_files[@]}"; do
    [[ "$path" != /* && "$path" != ../* && "$path" != */../* && "$path" != .git/* ]] \
        || fail "非法迁移路径：$path"
    [[ "$path" == backend/migrations/[0-9][0-9][0-9]_*.sql ]] \
        || fail "迁移文件必须使用三位编号命名且位于 backend/migrations/：$path"
done
set -u

ensure_supported_release_tree() {
    local commit_sha=$1
    local forbidden_path
    for forbidden_path in \
        backend/services/agent/runtime \
        backend/api/routes/runtime_admin.py \
        backend/config/runtime_read_tools.py \
        backend/services/agent/runtime/composition.py; do
        if git cat-file -e "${commit_sha}:$forbidden_path" 2>/dev/null; then
            fail "待发布/验收提交包含已废弃 Runtime 平台路径：$forbidden_path"
        fi
    done
}



read_production_release_commit() {
    release_remote_state read
}

append_migration_once() {
    local candidate=$1
    local existing
    for existing in "${migration_files[@]-}"; do
        [[ "$existing" == "$candidate" ]] && return
    done
    migration_files+=("$candidate")
}

collect_task_branch_migrations() {
    # 任务分支可能先有一次失败发布，随后只改代码再次发布。发布范围不能仅看
    # 本次 --file，而要把当前任务分支相对 main 新增的正向迁移一并交给迁移账本。
    [[ "$frontend_only" == true || "$release_mode" == rollback ]] && return
    git fetch --prune origin main >/dev/null \
        || fail "无法同步 origin/main，不能核验任务分支迁移"
    local merge_base status path
    merge_base=$(git merge-base origin/main "$commit_sha") \
        || fail "无法确定任务分支迁移基线"
    while IFS=$'\t' read -r status path; do
        [[ -n "$path" ]] || continue
        case "$status" in
            A)
                local source_only=false
                local excluded
                for excluded in "${source_only_files[@]-}"; do
                    [[ "$excluded" == "$path" ]] && source_only=true && break
                done
                [[ "$source_only" == true ]] || append_migration_once "$path"
                ;;
            M|R*)
                fail "迁移文件必须不可变，任务分支修改了既有迁移：$path"
                ;;
        esac
    done < <(
        git diff --name-status "$merge_base" "$commit_sha" -- \
            'backend/migrations/[0-9][0-9][0-9]_*.sql'
    )
    if ((${#migration_files[@]} > 0)); then
        info "已收集任务分支待核验迁移：${migration_files[*]}"
    fi
}

record_local_deployed_candidate() {
    local commit_sha=$1
    git config extensions.worktreeConfig true
    git config --worktree codex.taskDeployedCommit "$commit_sha"
}

sync_task_branch_with_latest_main() {
    [[ "$release_mode" == preview ]] || return 0
    [[ -n "${branch:-}" ]] || fail "任务候选缺少分支信息，无法同步最新 main"
    [[ -z "$(git status --porcelain --untracked-files=all)" ]] \
        || fail "任务工作树不干净，无法在部署前同步最新 main"

    git fetch --prune origin main >/dev/null \
        || fail "无法同步 origin/main，拒绝部署可能过期的任务代码"
    local latest_main
    latest_main=$(git rev-parse origin/main)
    release_test_base=$latest_main
    if git merge-base --is-ancestor "$latest_main" "$commit_sha"; then
        info "任务候选已包含最新 main：$latest_main"
        return
    fi

    [[ -z "$reviewed_sha" ]] \
        || fail "审批后main已更新；请在原任务合入最新main，重新检查并审批新SHA"

    info "部署前同步最新 main：$latest_main"
    if ! git merge --no-ff --no-edit "$latest_main"; then
        fail "自动同步最新 main 出现冲突；请在当前任务工作树解决并提交冲突后，再部署最新任务提交"
    fi
    commit_sha=$(git rev-parse HEAD)
    git push origin "$branch" \
        || fail "已同步最新 main，但无法推送合并后的任务提交"
    info "任务候选已同步最新 main，继续测试与部署：$commit_sha"
    [[ "$skip_test" == false ]] \
        || fail "main 合入后候选已改变，请对新候选补充必要验证后再复用测试；尚未开始生产部署"
}

verify_reviewed_release() {
    [[ -n "$reviewed_sha" ]] || return 0
    [[ "$commit_sha" == "$reviewed_sha" && "$(git rev-parse HEAD)" == "$reviewed_sha" ]] \
        || fail "当前代码不等于已检查和审批的精确SHA"
    git merge-base --is-ancestor origin/main "$reviewed_sha" \
        || fail "审批后main已更新，必须重新集成、检查与审批"
    local remote_sha current source
    remote_sha=$(git ls-remote origin "refs/heads/$branch" | awk '{print $1}')
    [[ "$remote_sha" == "$reviewed_sha" ]] || fail "审批后任务分支已变化，必须重新检查与审批"
    # Called under the existing shared server lock. Missing/uncertain metadata
    # never means an empty production server and never authorizes an overwrite.
    current=$(read_production_release_commit) || fail "生产版本标记未知，拒绝自动发布"
    [[ "$current" =~ ^[0-9a-f]{40}$ ]] || fail "生产版本标记格式无效"
    git cat-file -e "${current}^{commit}" 2>/dev/null \
        || fail "当前生产提交不在已获取历史中，拒绝自动覆盖"
    git merge-base --is-ancestor "$current" "$reviewed_sha" \
        || fail "候选未包含当前生产代码；先同步原任务再重新检查"
    if [[ "$current" != "$reviewed_sha" ]] && ! git merge-base --is-ancestor "$current" origin/main; then
        source=$(release_remote_state read-source) || fail "待验收生产任务来源未知"
        [[ "$source" == "$branch" ]] \
            || fail "其他任务仍待生产验收，先验收合入main；禁止覆盖"
    fi
}

verify_local_production() {
    [[ -z "$reviewed_sha" && "$release_mode" == preview ]] || return 0
    local current source recovery
    if current=$(read_production_release_commit 2>/dev/null); then
        [[ "$current" =~ ^[0-9a-f]{40}$ ]] || fail "生产版本标记格式无效"
        git merge-base --is-ancestor "$current" "$commit_sha" || fail "当前候选未包含生产版本"
        if ! git merge-base --is-ancestor "$current" origin/main; then
            source=$(release_remote_state read-source) || fail "生产任务来源未知"
            [[ "$source" == "$branch" ]] || fail "其他任务仍待验收，禁止覆盖"
        fi
        # A recovery receipt may coexist with an unchanged, accepted baseline.
        recovery=$(release_remote_state read-recovery optional) || fail "无法核对恢复记录"
        [[ -n "$recovery" ]] || return 0
    else
        recovery=$(release_remote_state read-recovery) || fail "生产状态未知；先显式核查并恢复失败发布"
    fi
    current=$(printf '%s\n' "$recovery" | head -n 1)
    source=$(printf '%s\n' "$recovery" | tail -n 1)
    [[ "$current" =~ ^[0-9a-f]{40}$ && "$source" == "$branch" ]] || fail "恢复记录不属于当前任务"
    git merge-base --is-ancestor "$current" "$commit_sha" || fail "候选未包含已核查的失败版本"
}

release_worktree=''
integration_worktree=''
release_executor_state=not_started
acceptance_state_write_unconfirmed=false
# shellcheck source=deploy/release-coordination.sh
source "$repo_root/deploy/release-coordination.sh"
cleanup_temp_worktrees() {
    local operation_exit=$?
    [[ -z "$release_worktree" ]] \
        || git -C "$main_repo_root" worktree remove --force "$release_worktree" >/dev/null 2>&1 || true
    [[ -z "$integration_worktree" ]] \
        || git -C "$main_repo_root" worktree remove --force "$integration_worktree" >/dev/null 2>&1 || true
    local retained_reason=''
    case "$release_executor_state" in
        in_flight|unconfirmed) retained_reason=executor_unconfirmed ;;
    esac
    if [[ -n "$resume_owner" && "$operation_exit" != 0 ]]; then
        retained_reason=resume_incomplete
    fi
    if [[ -z "$retained_reason" && "$release_state_write_unconfirmed" == true ]]; then
        retained_reason=production_state_unconfirmed
    fi
    if [[ -z "$retained_reason" && "$acceptance_state_write_unconfirmed" == true ]]; then
        retained_reason=stable_main_unconfirmed
    fi
    if [[ "$release_lock_owned" == true && -n "$retained_reason" ]]; then
        echo "RELEASE_LOCK_RESULT status=retained reason=$retained_reason executor_state=$release_executor_state main_write_unconfirmed=$acceptance_state_write_unconfirmed operation_exit=$operation_exit path=${REMOTE_APP_DIR}.release-lock; 远端操作可能仍在执行，核验停止后才可恢复，禁止自动重跑" >&2
        cleanup_cloud
        [[ "$operation_exit" -ne 0 ]] || exit 1
        return
    fi
    if ! release_owned_lock; then
        echo "RELEASE_LOCK_RESULT status=retained operation_exit=$operation_exit path=${REMOTE_APP_DIR}.release-lock; 已完成步骤不撤销，需核验锁所有者后恢复" >&2
        cleanup_cloud
        [[ "$operation_exit" -ne 0 ]] || exit 1
    else
        cleanup_cloud
    fi
}
trap cleanup_temp_worktrees EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

require_clean_primary_main() {
    local git_dir state changes hidden
    [[ "$(git rev-parse --show-toplevel)" == "$(pwd -P)" ]] || fail "主工作树路径不符"
    git_dir=$(git rev-parse --absolute-git-dir) || fail "无法定位主工作树 Git 目录"
    for state in MERGE_HEAD CHERRY_PICK_HEAD REVERT_HEAD rebase-apply rebase-merge sequencer index.lock; do
        [[ ! -e "$git_dir/$state" ]] || fail "主工作树有未完成的 Git 操作：$state"
    done
    # status 会漏掉 assume-unchanged 或 skip-worktree 标记下的改动。
    hidden=$(git ls-files -v | LC_ALL=C awk '/^[a-zS] / { hidden=1 } END { print hidden+0 }') \
        || fail "无法核实主工作树索引"
    [[ "$hidden" == 0 ]] || fail "主工作树有跳过检查的文件，无法确认工作区干净"
    changes=$(git --no-optional-locks status --porcelain --untracked-files=all --ignore-submodules=none) \
        || fail "无法核实主工作树状态"
    [[ -z "$changes" ]] || fail "主工作树有本地修改或未跟踪文件，保留现场"
    [[ "$(git symbolic-ref -q HEAD)" == refs/heads/main ]] || fail "主工作树未检出 main，保留当前分支"
}

sync_accepted_main() (
    local target=$1
    cd "$main_repo_root" || fail "无法进入主工作树"
    require_clean_primary_main
    git merge-base --is-ancestor HEAD "$target" || fail "本地 main 有独有提交或分叉，无法快进"
    git merge --quiet --ff-only --no-autostash --no-overwrite-ignore "$target" \
        || fail "主目录快进失败，请核对本地文件和 Git 状态"
    require_clean_primary_main
    [[ "$(git rev-parse HEAD)" == "$target" ]] || fail "快进后主目录版本不符"
)

accept_and_close_task() {
    local branch
    branch=$(git symbolic-ref --quiet --short HEAD) \
        || fail "当前不是任务分支，不能清理工作树"
    [[ "$branch" == codex/task/* ]] \
        || fail "清理工作树只能在 codex/task/* 分支执行，实际分支：$branch"
    [[ -z "$(git status --porcelain --untracked-files=all)" ]] \
        || fail "当前任务工作树不干净，不能清理"

    acquire_release_lock "$release_config" \
        || fail "无法取得生产发布/验收锁，任务工作树保留"

    git fetch --prune origin main "$branch" >/dev/null \
        || fail "无法同步 origin/main 和任务分支，不能清理"
    local candidate_sha remote_task_sha
    candidate_sha=$(git rev-parse HEAD)
    remote_task_sha=$(git rev-parse "origin/$branch")
    [[ "$candidate_sha" == "$remote_task_sha" ]] \
        || fail "本地任务分支未与远程同步，不能清理"
    ensure_supported_release_tree "$candidate_sha"

    local deployed_sha
    deployed_sha=$(read_production_release_commit) \
        || fail "无法读取生产发布标记，拒绝在未核验候选的情况下清理"
    [[ "$deployed_sha" == "$candidate_sha" ]] \
        || fail "当前任务提交尚未作为生产测试版本部署：生产=$deployed_sha，任务=$candidate_sha"

    integration_worktree=$(mktemp -d "${TMPDIR:-/tmp}/everydayai-accept.XXXXXX")
    git worktree add --detach "$integration_worktree" origin/main >/dev/null
    if ! git -C "$integration_worktree" merge --no-ff --no-edit "origin/$branch"; then
        fail "任务分支与 origin/main 合并冲突，未修改 main，任务工作树保留"
    fi

    local final_sha candidate_tree final_tree
    final_sha=$(git -C "$integration_worktree" rev-parse HEAD)
    candidate_tree=$(git rev-parse "${candidate_sha}^{tree}")
    final_tree=$(git -C "$integration_worktree" rev-parse "${final_sha}^{tree}")
    [[ "$candidate_tree" == "$final_tree" ]] \
        || fail "最终 main 包含未测试代码，拒绝标记稳定或清理；请先重新提交部署最终合并版本"


    acceptance_state_write_unconfirmed=true
    git -C "$integration_worktree" push origin HEAD:refs/heads/main \
        || fail "推送 main 失败，任务工作树保留"
    git fetch --prune origin main >/dev/null \
        || fail "main 已推送但无法核实 origin/main，保留任务工作树"
    [[ "$(git rev-parse origin/main)" == "$final_sha" ]] \
        || fail "origin/main 与已验收合并提交不一致，拒绝继续清理"
    acceptance_state_write_unconfirmed=false

    if ! sync_accepted_main "$final_sha"; then
        echo "TASK_ACCEPTANCE_RESULT status=failed deployed_commit=$candidate_sha stable_main=$final_sha deployment=skipped local_main=unconfirmed" >&2
        fail "远端 main 已核实，主目录同步未确认。保留任务，解决本地问题并核实候选后再继续验收"
    fi
    ./scripts/task-worktree.sh sync-stable-base --commit "$final_sha" --exclude-path "$repo_root"
    cd "$main_repo_root"
    "$repo_root/scripts/task-worktree.sh" close --path "$repo_root" --confirm
    echo "TASK_ACCEPTANCE_RESULT status=success deployed_commit=$candidate_sha stable_main=$final_sha deployment=skipped local_main=synced"
}

if [[ "$accept_and_close" == true ]]; then
    accept_and_close_task
    exit 0
fi

if [[ -z "$rollback_sha" && -z "$deploy_task_sha" && -z "$deploy_main_sha" ]]; then
    branch=$(git symbolic-ref --quiet --short HEAD) \
        || fail "当前不是分支，拒绝提交任务"
    [[ "$branch" == codex/task/* ]] \
        || fail "任务提交必须在 codex/task/* 工作树中，实际分支：$branch"
    git diff --cached --quiet || fail "已有暂存内容，无法确认其是否属于本次发布"

    declare -a changed_files=()
    while IFS= read -r path; do
        [[ -n "$path" ]] && changed_files+=("$path")
    done < <(
        {
            git -c core.quotePath=false diff --name-only
            git -c core.quotePath=false ls-files --others --exclude-standard -- \
                . ':(exclude).codex/**' ':(exclude)worktrees/**'
        } | sort -u
    )

    set +u
    for changed in "${changed_files[@]}"; do
        allowed=false
        for task_file in "${task_files[@]}" "${source_only_files[@]}"; do
            if [[ "$changed" == "$task_file" ]]; then
                allowed=true
                break
            fi
        done
        [[ "$allowed" == true ]] || fail "工作区存在未列入发布范围的变更：$changed"
    done
    set -u

    if ((${#task_files[@]} > 0)); then
        for task_file in "${task_files[@]}"; do
            if [[ ! -e "$task_file" ]]; then
                git diff --name-status -- "$task_file" | awk '$1 == "D" { found = 1 } END { exit !found }' \
                    || fail "发布文件不存在且未标记删除：$task_file"
            fi
        done
    fi
    if ((${#source_only_files[@]} > 0)); then
        for source_only_file in "${source_only_files[@]}"; do
            [[ -e "$source_only_file" ]] || fail "发布文件不存在：$source_only_file"
        done
    fi
    if ((${#migration_files[@]} > 0)); then
        for migration_file in "${migration_files[@]}"; do
            [[ -e "$migration_file" ]] || fail "迁移文件不存在：$migration_file"
        done
    fi


    if ((${#source_only_files[@]} > 0)); then
        git add -A -- "${task_files[@]}" "${source_only_files[@]}"
    else
        git add -A -- "${task_files[@]}"
    fi
    git diff --cached --quiet && fail "指定文件没有可提交的变更"
    git commit -m "$message"
    commit_sha=$(git rev-parse HEAD)
    git push origin "$branch"
    release_source=$branch
    release_mode=preview
    info "任务提交并推送完成，开始部署生产测试：$commit_sha"
elif [[ -n "$deploy_task_sha" ]]; then
    branch=$(git symbolic-ref --quiet --short HEAD) \
        || fail "当前不是任务分支，拒绝部署任务提交"
    [[ "$branch" == codex/task/* ]] \
        || fail "--deploy-task 仅允许当前 codex/task/* 分支使用"
    git cat-file -e "${deploy_task_sha}^{commit}" \
        || fail "--deploy-task 目标不是有效提交：$deploy_task_sha"
    commit_sha=$(git rev-parse "${deploy_task_sha}^{commit}")
    git merge-base --is-ancestor "$commit_sha" HEAD \
        || fail "--deploy-task 目标不属于当前任务分支"
    remote_task_sha=$(git ls-remote origin "refs/heads/$branch" | awk '{print $1}')
    [[ "$remote_task_sha" == "$commit_sha" ]] \
        || fail "--deploy-task 目标尚未作为当前任务分支的远端最新提交推送"
    release_source=$branch
    release_mode=preview
    info "已确认重新部署任务提交：$commit_sha"
elif [[ -n "$deploy_main_sha" ]]; then
    git fetch --prune origin main >/dev/null \
        || fail "无法同步 origin/main，拒绝依据可能过期的生产来源发布"
    git cat-file -e "${deploy_main_sha}^{commit}" \
        || fail "部署目标不是有效提交：$deploy_main_sha"
    git merge-base --is-ancestor "$deploy_main_sha" origin/main \
        || fail "部署目标不在 origin/main 历史中，拒绝发布：$deploy_main_sha"
    commit_sha=$(git rev-parse "${deploy_main_sha}^{commit}")
    release_source=origin/main
    release_mode=main
    info "生产来源确认：$release_source -> $commit_sha"
else
    git fetch --prune origin main >/dev/null \
        || fail "无法同步 origin/main，拒绝依据可能过期的回滚来源发布"
    git cat-file -e "${rollback_sha}^{commit}" \
        || fail "回滚目标不是有效提交：$rollback_sha"
    git merge-base --is-ancestor "$rollback_sha" origin/main \
        || fail "回滚目标不在 origin/main 历史中，拒绝发布：$rollback_sha"
    commit_sha=$(git rev-parse "${rollback_sha}^{commit}")
    release_source=origin/main
    release_mode=rollback
    info "回滚目标确认：$commit_sha"
fi

# No partial deployment or legacy executor across the incompatible writer change.
cutover_path=backend/migrations/410_change_set_commit_gate.sql
if [[ -f "$repo_root/$cutover_path" ]]; then
    git cat-file -e "$commit_sha:$cutover_path" 2>/dev/null || fail "目标缺少新写入契约，禁止旧版回退"
    git grep -q '^# TASK_STOPPED_CUTOVER=1$' "$commit_sha" -- deploy/deploy.sh || fail "目标不支持停机迁移"
    git cat-file -e "$commit_sha:deploy/verify-cutover.py" 2>/dev/null || fail "目标缺少停机核验"
fi

if [[ -n "$resume_owner" ]]; then
    python3 -IB deploy/recovery-evidence.py --resume-cutover "$resume_owner" "$commit_sha" ||
        fail "原进程或失败阶段未核实"
    load_release_coordination_config "$release_config" || fail "恢复配置缺失"
    release_lock_token=$resume_owner
    release_remote_state assert || fail "原锁不匹配"
    git fetch origin main || fail "主线核验失败"
    release_test_base=$(git rev-parse origin/main)
    git merge-base --is-ancestor "$release_test_base" "$commit_sha" || fail "主线已变化，禁止沿用原恢复"
    ! git cat-file -e "origin/main:$cutover_path" 2>/dev/null || fail "主线已完成迁移"
    git cat-file -e "$commit_sha:$cutover_path" || fail "缺少原迁移"
else
    acquire_release_lock "$release_config" || fail "无法取得生产发布/验收锁，已创建的任务提交保留"
    sync_task_branch_with_latest_main
fi
collect_task_branch_migrations
if [[ "$release_mode" == preview && "$(git rev-parse origin/main)" != "$release_test_base" ]]; then
    fail "迁移检查期间 main 已更新，请重新同步候选"
fi
if git cat-file -e "$commit_sha:$cutover_path" 2>/dev/null &&
   ! git cat-file -e "origin/main:$cutover_path" 2>/dev/null; then
    [[ "$release_mode" == preview && "$frontend_only" == false && "$backend_only" == false &&
       "$skip_test" == false && "$enable_knowledge" == false && "$enable_agent_task_execution" == false &&
       "$enable_oss_internal" == false && "$publish_reference_prompts_skill" == false &&
       -z "$platform_skill_target" &&
       -z "$chat_image_skill_target" && "$(git rev-parse HEAD)" == "$commit_sha" ]] ||
        fail "首次迁移只允许当前完整候选，禁止搭载配置或切换 Skill"
    full_test=true
    python3 -IB deploy/verify-cutover.py manifest "${migration_files[@]}" >/dev/null ||
        fail "任务迁移清单不完整或顺序错误"
fi
ensure_supported_release_tree "$commit_sha"
verify_reviewed_release
if [[ -n "$resume_owner" ]]; then
    resume_nonce=$(python3 -I -c 'import secrets; print(secrets.token_hex(32))')
    remote_exec /var/www/everydayai/backend/venv/bin/python - --resume-cutover "$resume_owner" \
        "$commit_sha" "$branch" "$resume_nonce" < deploy/recover-release.py ||
        fail "停机现场不满足恢复条件，保留原锁"
    release_lock_owned=true
else
    verify_local_production
    if [[ "$release_mode" == preview ]]; then
        release_remote_state begin "$commit_sha" "$branch" || fail "无法记录本次发布归属"
    fi
fi

set +u
for migration_file in "${migration_files[@]}"; do
    git cat-file -e "${commit_sha}:${migration_file}" \
        || fail "目标提交不包含迁移文件：$migration_file"
done
set -u

release_worktree=$(mktemp -d "${TMPDIR:-/tmp}/everydayai-release.XXXXXX")
(umask 022; git worktree add --detach "$release_worktree" "$commit_sha" >/dev/null)
if [[ -f "$release_config" ]]; then
    (umask 077; cp "$release_config" "$release_worktree/deploy/config.env")
else
    fail "缺少 deploy/config.env，不能执行生产发布"
fi

log_root=$(git rev-parse --path-format=absolute --git-common-dir)/release-logs
mkdir -p "$log_root"
chmod 700 "$log_root"
release_log="$log_root/$(date -u +%Y%m%dT%H%M%SZ)-${commit_sha}-$$.log"
(umask 077; : > "$release_log")
chmod 600 "$release_log"
info "本次私有发布日志：$release_log"
deploy_status_file="$release_worktree/.deploy-execution-status"
pushd "$release_worktree" >/dev/null
chmod +x deploy/deploy.sh
deploy_args=()
[[ "$enable_oss_internal" == false ]] || deploy_args+=(--enable-oss-internal)
if [[ "$enable_knowledge" == true ]]; then
    [[ "$frontend_only" == false ]] || fail "--enable-knowledge 需要后端发布"
    deploy_args+=(--enable-knowledge)
fi
[[ "$enable_agent_task_execution" == false ]] || deploy_args+=(--enable-agent-task-execution)
[[ "$frontend_only" == true ]] && deploy_args+=(--frontend-only)
[[ "$backend_only" == true ]] && deploy_args+=(--backend-only)
if [[ "$skip_test" == true ]]; then
    if grep -qx '# TASK_TEST_EVIDENCE=1' deploy/deploy.sh && [[ -f scripts/ci/release_tests.py ]]; then
        deploy_args+=(--skip-test)
    else
        info "旧执行器不支持证据校验，照常运行测试"
    fi
fi
if [[ "$frontend_only" != true ]]; then
    if ((${#task_files[@]} > 0)); then
        for task_file in "${task_files[@]}"; do
            case "$task_file" in
                backend/migrations/[0-9][0-9][0-9]_*.sql)
                    # A reverted, never-merged task migration is a deletion,
                    # not a request to apply a file absent from this candidate.
                    [[ -f "$task_file" ]] || continue
                    append_migration_once "$task_file"
                    ;;
            esac
        done
    fi
    if ((${#migration_files[@]} > 0)); then
        for migration_file in "${migration_files[@]}"; do
            deploy_args+=(--migration-file "$migration_file")
        done
    fi
fi
set +u
document_base=
# Only executors that also check the exact selected packages can use automatic code selection.
if [[ -n "$platform_skill_target" ]] && ! grep -q '^# PLATFORM_SKILL_TEST_PROTOCOL=1$' deploy/deploy.sh; then
    [[ ${#platform_skill_targets[@]} == 1 ]] || fail "旧执行器不支持多包发布"
    full_test=true
fi
# Operations not described by the code diff still require full suites.
if [[ "$full_test" == true || ${#deploy_args[@]} -gt 0 || -n "$chat_image_skill_target" || -n "$platform_skill_scope_source" || "$publish_reference_prompts_skill" == true ]]; then
    document_base=$release_test_base
    release_test_base=
    info "显式发布选项或附加操作，沿用发布端完整测试范围"
fi
if [[ ${#deploy_args[@]} -gt 0 ]]; then
    deploy_command=(bash deploy/deploy.sh "${deploy_args[@]}")
else
    deploy_command=(bash deploy/deploy.sh)
fi
set -u
# Older executors must not independently establish provenance. Their application
# code can still be deployed from an exact rollback/retry commit under this lock.
executor_context=release.sh-legacy-executor
if grep -q '^# TASK_DEPLOY_PROTOCOL=2$' deploy/deploy.sh; then
    executor_context=release.sh
fi
# A wrong database must fail without destroying the currently tested candidate.
# Prefer the exact candidate helper; retain the caller's guard for old rollback
# targets that predate this check.
database_guard=deploy/verify-production-database.py
[[ -f "$database_guard" ]] || database_guard="$repo_root/deploy/verify-production-database.py"
[[ -f "$database_guard" ]] || fail '缺少生产数据库核验入口'
ssh -p "$SERVER_PORT" -o ConnectTimeout=30 -o BatchMode=yes \
    "$SERVER_USER@$SERVER_HOST" /var/www/everydayai/backend/venv/bin/python - \
    < "$database_guard" || fail '生产数据库身份核验失败，保留原生产候选，未启动部署'
# Snapshot the current assignment before replacing any production files.
# The new publisher is not on the server yet, so pass its source as one
# quoted Python argument and keep stdin available for the reviewed package.
platform_skill_stage() {
    local phase=$1 helper=deploy/publish-platform-skill.py quoted
    local -a program options sources
    local i
    options=(--lock-token "$release_lock_token")
    sources=()
    for i in "${!platform_skill_targets[@]}"; do
        sources+=(--source "examples/skills/catalog/platform/${platform_skill_targets[i]}" --sha256 "${platform_skill_hashes[i]}")
        options+=(--sha256 "${platform_skill_hashes[i]}")
    done
    if [[ -n "$platform_skill_scope_source" ]]; then
        options+=(--inherit-from "$platform_skill_scope_source")
    fi
    case "$phase" in
        preflight)
            quoted=$(python3 -IB -c 'import pathlib, shlex, sys; print(shlex.quote(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")))' "$helper") || return 1
            program=(-c "$quoted")
            ;;
        apply) program=("/var/www/everydayai/$helper") ;;
        *) return 1 ;;
    esac
    echo "DEPLOY_STAGE stage=platform_skill_$phase"
    python3 -IB "$helper" pack "${sources[@]}" \
        | ssh -p "$SERVER_PORT" -o ConnectTimeout=30 -o BatchMode=yes "$SERVER_USER@$SERVER_HOST" \
            /var/www/everydayai/backend/venv/bin/python -IB "${program[@]}" "$phase" "${options[@]}"
}
if [[ -n "$platform_skill_target" ]]; then
    platform_skill_stage preflight >>"$release_log" 2>&1 \
        || fail "平台 Skill 预检失败，未同步生产，详见私有发布日志"
fi
if ! grep -q '^# TASK_DEPLOY_INVALIDATION_PROTOCOL=1$' deploy/deploy.sh; then
    release_remote_state invalidate || fail "无法使旧生产候选失效，未启动部署"
fi
# FD 3 carries only structured plans from the locked test runner. Keep executor
# stdout/stderr private, including failures and anything printed by tests.
release_executor_state=in_flight
if ! EVERYDAYAI_RELEASE_PLAN_FD=3 \
    EVERYDAYAI_RESUME_NONCE="$resume_nonce" \
    EVERYDAYAI_RELEASE_CONTEXT="$executor_context" \
    EVERYDAYAI_RELEASE_PROTOCOL=2 \
    EVERYDAYAI_RELEASE_LOCK_TOKEN="$release_lock_token" \
    EVERYDAYAI_RELEASE_COMMIT="$commit_sha" \
    EVERYDAYAI_DOCUMENT_BASE="$document_base" \
    EVERYDAYAI_PLATFORM_SKILL_TARGETS="$platform_skill_manifest" \
    EVERYDAYAI_TEST_BASE="$release_test_base" \
    EVERYDAYAI_RELEASE_MODE="$release_mode" \
    EVERYDAYAI_DEPLOY_STATUS_FILE="$deploy_status_file" \
    "${deploy_command[@]}" 3>&1 >"$release_log" 2>&1; then
    release_executor_state=unconfirmed
    if grep -q '^# TASK_DEPLOY_RESULT_PROTOCOL=1$' deploy/deploy.sh \
        && [[ -f "$deploy_status_file" ]] \
        && [[ "$(cat "$deploy_status_file")" == preflight_failed ]]; then
        release_executor_state=failed_safe
    fi
    if [[ "$release_executor_state" != failed_safe ]]; then
        release_remote_state invalidate \
        || echo 'RELEASE_CANDIDATE_RESULT status=unknown; 无法确认失败部署后的候选已清除，禁止验收' >&2
    fi
    echo "RELEASE_RESULT status=failed executor_state=$release_executor_state commit=$commit_sha log=$release_log" >&2
    exit 1
fi
if [[ -n "$chat_image_skill_target" ]]; then
    skill_source=examples/skills/catalog/platform/chat-image-orchestration/v3/SKILL.md
    if ! (
        set -e
        echo 'DEPLOY_STAGE stage=chat_image_skill'
        python3 -c 'import json, pathlib, sys; print(json.dumps({"target": json.loads(pathlib.Path(sys.argv[1]).read_text()), "source": pathlib.Path(sys.argv[2]).read_bytes().decode("utf-8")}))' \
            "$chat_image_skill_target" "$skill_source" \
            | ssh -p "$SERVER_PORT" -o ConnectTimeout=10 -o BatchMode=yes "$SERVER_USER@$SERVER_HOST" \
                /var/www/everydayai/backend/venv/bin/python \
                /var/www/everydayai/deploy/publish-chat-image-skill.py --lock-token "$release_lock_token"
    ) >>"$release_log" 2>&1; then
        release_executor_state=unconfirmed
        echo "RELEASE_RESULT status=failed stage=chat_image_skill commit=$commit_sha log=$release_log" >&2
        exit 1
    fi
fi

if [[ "$publish_reference_prompts_skill" == true ]]; then
    if ! (
        set -e
        echo 'DEPLOY_STAGE stage=reference_prompts_skill'
        ssh -p "$SERVER_PORT" -o ConnectTimeout=10 -o BatchMode=yes "$SERVER_USER@$SERVER_HOST" \
            /var/www/everydayai/backend/venv/bin/python \
            /var/www/everydayai/deploy/publish-reference-prompts-skill.py --lock-token "$release_lock_token" \
            < examples/skills/catalog/platform/reference-image-prompts/v5/SKILL.md
    ) >>"$release_log" 2>&1; then
        release_executor_state=unconfirmed
        echo "RELEASE_RESULT status=failed stage=reference_prompts_skill commit=$commit_sha log=$release_log" >&2
        exit 1
    fi
fi

if [[ -n "$platform_skill_target" ]]; then
    if ! platform_skill_stage apply >>"$release_log" 2>&1; then
        release_executor_state=unconfirmed
        echo "RELEASE_RESULT status=failed stage=platform_skill_apply commit=$commit_sha log=$release_log" >&2
        exit 1
    fi
fi

release_executor_state=completed
popd >/dev/null

acceptance_candidate=false
status_after=DEPLOYED_PARTIAL
if [[ "$frontend_only" == false && "$backend_only" == false ]]; then
    release_remote_state record "$commit_sha" "$release_mode" "$release_source" \
        || fail "部署已完成，但无法建立可验收候选；任务保留，禁止验收"
    acceptance_candidate=true
    status_after=DEPLOYED_PENDING_ACCEPTANCE
    if [[ "$release_mode" == preview ]]; then
        record_local_deployed_candidate "$commit_sha"
    fi
fi
echo "RELEASE_RESULT status=success commit=$commit_sha source=$release_source mode=$release_mode status_after=$status_after acceptance_candidate=$acceptance_candidate"
