#!/bin/bash
# billion-context/version.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "${SCRIPT_DIR}/../.functions/github.sh"
source "${SCRIPT_DIR}/../.functions/version.sh"

LAST_VERSION=0.1.219
OWNER="ranxianglei"
REPO="billion-context"
DAYS_BEFORE=3

# 上游版本号带 v 前缀，npm 安装需要去掉前缀
filter_billion_context_tags() {
    local tags_json="$1"
    echo "$tags_json" | jq '
      map(select(
        .name | test("^v[0-9]+\\.[0-9]+\\.[0-9]+$")
      ))
    '
}

main() {
    log_info "检测 $OWNER/$REPO 的新版本"

    local all_tags
    all_tags=$(query_github_tags "$OWNER" "$REPO") || {
        log_error "查询GitHub tags失败"
        echo "current_version="
        echo "last_version=${LAST_VERSION}"
        return 1
    }

    local filtered_tags
    filtered_tags=$(filter_billion_context_tags "$all_tags")

    local cutoff_timestamp
    cutoff_timestamp=$(days_ago_timestamp "$DAYS_BEFORE") || {
        log_error "计算截止时间失败"
        echo "current_version="
        echo "last_version=${LAST_VERSION}"
        return 1
    }

    local stable_tags
    stable_tags=$(filter_tags_before_date "$filtered_tags" "$cutoff_timestamp")

    local stable_version
    stable_version=$(get_latest_tag "$stable_tags")

    local current_version=""
    if [[ -n "$stable_version" ]]; then
        current_version="${stable_version#v}"
    fi

    if [[ -z "$current_version" ]]; then
        log_warning "未找到符合条件的版本"
        echo "current_version="
        echo "last_version=${LAST_VERSION}"
        return 0
    fi

    echo "current_version=${current_version}"
    echo "last_version=${LAST_VERSION}"
}

main "$@"
