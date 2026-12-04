#!/bin/bash
# trimmedia/version.sh
#
# 版本语义：镜像只跟随**影视应用本体**的版本（云端 trim.media 的 lastVersion，
# 形如 0.9.8-1，即 semver + 可选的 -修订号）。飞牛系统文件（mediasrv/ffmpeg）
# 取自官方镜像，不参与版本号 —— 否则系统小版本一动就要重建。
#
# 输出（供 CI 写入 $GITHUB_OUTPUT）：
#   current_version=<云端当前版本>
#   last_version=<上次构建的版本>
#   should_build=true|false
#   build_reason=...
#
# 只有确认「云端版本更新」才输出新版本；查询失败时退出非零，回退时保持 last_version。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/../.functions/utils.sh"
# 应用中心要求 authx 签名，签名细节统一放在 .functions/fnos.sh
source "${SCRIPT_DIR}/../.functions/fnos.sh"

LAST_VERSION=0.9.8-1
APP_NAME="trim.media"

# 版本比较（GNU sort -V）：$1 > $2 返回 0
version_gt() {
    [[ "$1" == "$2" ]] && return 1
    [[ "$(printf '%s\n%s\n' "$1" "$2" | sort -V | tail -1)" == "$1" ]]
}

emit() {
    echo "current_version=$1"
    echo "last_version=${LAST_VERSION}"
    echo "should_build=$2"
    echo "build_reason=$3"
}

main() {
    log_info "检测 ${APP_NAME} 的新版本（当前记录：${LAST_VERSION}）"

    local v_x86 v_arm current
    if ! v_x86=$(fnos_app_version x86 "$APP_NAME"); then
        log_error "查询云端 x86 版本失败"
        emit "${LAST_VERSION}" false query_failed
        return 1
    fi
    if ! v_arm=$(fnos_app_version arm "$APP_NAME"); then
        log_error "查询云端 arm 版本失败"
        emit "${LAST_VERSION}" false query_failed
        return 1
    fi

    # 两个架构的版本应当一致；不一致说明云端发布到一半，先不构建
    if [[ "$v_x86" != "$v_arm" ]]; then
        log_warning "x86=${v_x86} 与 arm=${v_arm} 版本不一致，跳过本次构建"
        emit "${LAST_VERSION}" false arch_version_mismatch
        return 0
    fi
    current="$v_x86"

    if version_gt "$current" "$LAST_VERSION"; then
        log_success "发现新版本：${current}（原 ${LAST_VERSION}）"
        emit "$current" true new_version
    elif [[ "$current" == "$LAST_VERSION" ]]; then
        log_info "版本未变化：${current}，跳过构建"
        emit "$current" false unchanged
    else
        log_warning "云端版本 ${current} 低于已构建的 ${LAST_VERSION}，跳过（不回退）"
        emit "${LAST_VERSION}" false downgrade_ignored
    fi
}

main "$@"
