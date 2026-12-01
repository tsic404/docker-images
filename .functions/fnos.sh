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
    nonce=$(_nonce)
    timestamp="$(date +%s%3N)"
    content=$(_md5 "$body")
    local sign
    sign=$(_md5 "${FNOS_SECRET}_${path}_${nonce}_${timestamp}_${content}_${FNOS_APIKEY}")
    printf 'nonce=%s&timestamp=%s&sign=%s\n' "$nonce" "$timestamp" \
        "$sign"
}

# POST 到应用中心，输出响应体。参数: path（不含 /api/v1 前缀）、platform、[请求体]
fnos_post() {
    local path="$1"
    local platform="$2"
    local body="${3:-$FNOS_BODY}"
    curl -fsS -X POST "${FNOS_API}${path}" \
        -H 'Accept: application/json' \
        -H 'Content-Type: application/json' \
        -H "trim-machine-id: ${TRIM_MACHINE_ID:-0000000000000000000000000000000000000000}" \
        -H "trim-os-version: ${TRIM_OS_VERSION:-1.2.0701}" \
        -H "trim-platform: ${platform}" \
        -H "authx: $(fnos_authx "/api/v1${path}" "$body")" \
        -d "$body"
}
