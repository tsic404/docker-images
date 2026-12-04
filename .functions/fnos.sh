#!/bin/bash
# .functions/fnos.sh
# 飞牛应用中心（aps.fnnas.com）请求签名。
#
# 2026-09 起接口要求 authx 头，缺了只会返回 {"code":5000,"msg":"invalid sign"}，
# data 为 null —— 靠响应体判断版本号的脚本会静默变成“查不到版本”。
#
#   content = md5(请求体原始字节)
#   material = secret "_" path "_" nonce "_" timestamp "_" content "_" apikey
#   sign     = md5(material)
#   authx    = "nonce=<nonce>&timestamp=<毫秒时间戳>&sign=<sign>"
#
# path 必须带 /api/v1 前缀；请求体必须与真正发出去的那一份逐字节一致。

set -euo pipefail

readonly FNOS_API="https://aps.fnnas.com/api/v1"
readonly FNOS_BODY='{"language":"zh-CN"}'

_md5() {
    if command -v md5sum >/dev/null 2>&1; then
        printf '%s' "$1" | md5sum | cut -d' ' -f1
    else
        printf '%s' "$1" | md5 -q
    fi
}

_nonce() {
    if command -v shuf >/dev/null 2>&1; then
        shuf -i 100000-999999 -n 1
    else
        printf '%s' "$(( 100000 + RANDOM % 900000 ))"
    fi
}

# 打印 authx 头的值。参数: path（含 /api/v1）、请求体
fnos_authx() {
    local path="$1"
    local body="$2"
    local nonce timestamp content
    if [[ -z "${FNOS_APIKEY:-}" || -z "${FNOS_SECRET:-}" ]]; then
        # 不把凭据写进仓库：它们是公开仓库里的签名密钥，必须由 CI secret 注入。
        echo "缺少 FNOS_APIKEY / FNOS_SECRET（应在仓库 Settings → Secrets 配置）" >&2
        return 1
    fi
    nonce=$(_nonce) || return 1
    timestamp=$(date +%s%3N) || return 1
    content=$(_md5 "$body") || return 1
    local sign
    sign=$(_md5 "${FNOS_SECRET}_${path}_${nonce}_${timestamp}_${content}_${FNOS_APIKEY}") || return 1
    printf 'nonce=%s&timestamp=%s&sign=%s\n' "$nonce" "$timestamp" \
        "$sign"
}

# POST 到应用中心，输出响应体。参数: path（不含 /api/v1 前缀）、platform、[请求体]
fnos_post() {
    local path="$1"
    local platform="$2"
    local body="${3:-$FNOS_BODY}"
    local authx
    authx=$(fnos_authx "/api/v1${path}" "$body") || return 1
    curl -q -fsS -X POST "${FNOS_API}${path}" \
        -H 'Accept: application/json' \
        -H 'Content-Type: application/json' \
        -H "trim-machine-id: ${TRIM_MACHINE_ID:-0000000000000000000000000000000000000000}" \
        -H "trim-os-version: ${TRIM_OS_VERSION:-1.2.0701}" \
        -H "trim-platform: ${platform}" \
        -H "authx: ${authx}" \
        --data-binary "$body"
}

fnos_app_version() {
    local platform="$1" app_name="$2" app_id="${3:-null}"
    local response result
    response=$(fnos_post "/app/list" "$platform") || return 1
    if ! result=$(jq -ers --arg name "$app_name" --argjson id "$app_id" '
        if length != 1 or (.[0] | type) != "object" then "invalid_response"
        else .[0] |
            if .code == 5000 and .msg == "invalid sign" then "invalid_sign"
            elif .code != 0 then "api_error"
            elif (.data | type) != "object" or (.data.list | type) != "array" then "invalid_list"
            else
                (first(.data.list[] | objects |
                    select(.appName == $name or ($id != null and .appId == $id))) // null) |
                if . == null then "app_not_found"
                elif (.lastVersion | type == "string" and test("\\A[0-9]+\\.[0-9]+\\.[0-9]+(-[0-9]+)?\\z")) then .lastVersion
                else "bad_version_format"
                end
            end
        end
    ' <<< "$response" 2>/dev/null); then
        result=invalid_response
    fi

    case "$result" in
        invalid_response) printf '飞牛应用中心响应不是预期的 JSON 对象\n' >&2 ;;
        invalid_sign) printf '飞牛应用中心拒绝签名（code=5000, invalid sign）\n' >&2 ;;
        api_error) printf '飞牛应用中心返回错误或缺少成功状态\n' >&2 ;;
        invalid_list) printf '飞牛应用中心响应缺少有效的 data.list 数组\n' >&2 ;;
        app_not_found) printf '飞牛应用中心列表中找不到 %s\n' "$app_name" >&2 ;;
        bad_version_format) printf '飞牛应用中心返回了非预期的版本号\n' >&2 ;;
        *) printf '%s\n' "$result"; return 0 ;;
    esac
    return 1
}
