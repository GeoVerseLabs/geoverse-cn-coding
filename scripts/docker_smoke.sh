#!/usr/bin/env bash
# 镜像冒烟测试，CI（.github/workflows/ci.yml）与发布（release.yml）在 amd64、arm64 两种机器上各跑一遍。
#
# 1. 默认配置（不配密钥、只读内置数据）：健康检查、正向/逆向接口、版本号、许可文件、非 root 运行；
# 2. 生产常用配置（API Key + 在线编辑 + 挂载数据卷）：匿名被拒、/health 仍公开、管理界面静态页已打包、
#    admin 新增要素后可查到、MCP 可用、UID 10001 能写数据卷。
#
# 用法：scripts/docker_smoke.sh <镜像> [期望版本号]
set -euo pipefail

image=${1:?用法: scripts/docker_smoke.sh <镜像> [期望版本号]}
expect_version=${2:-}
port=${SMOKE_PORT:-18000}
name="cngeocoder-smoke-$$"
volume="cngeocoder-smoke-$$"
base="http://127.0.0.1:${port}"

cleanup() {
    docker rm -f "$name" >/dev/null 2>&1 || true
    docker volume rm -f "$volume" >/dev/null 2>&1 || true
}
trap cleanup EXIT

fail() {
    echo "✗ $*" >&2
    docker logs "$name" 2>&1 | tail -50 >&2 || true
    exit 1
}

# 从标准输入读 JSON，按 Python 表达式取值（d 为解析后的对象）
json() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

wait_ready() {
    for _ in $(seq 1 60); do
        curl -sf "$base/health" >/dev/null 2>&1 && return 0
        sleep 1
    done
    fail "60 秒内 /health 未就绪"
}

echo "镜像 ${image}（$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")）"

# ---- 1. 默认配置 ----
docker run -d --name "$name" -p "127.0.0.1:${port}:8000" "$image" >/dev/null
wait_ready
echo "✓ /health"

district=$(curl -sf --get --data-urlencode "address=北京市朝阳区" "$base/v1/geocode" \
    | json "d['status'] + ' ' + d['results'][0]['adcode']['district']") || fail "/v1/geocode 请求失败"
[ "$district" = "ok 110105" ] || fail "/v1/geocode 结果不对：$district"
echo "✓ /v1/geocode"

district=$(curl -sf "$base/v1/reverse?location=116.4551,39.9087&coordsys=gcj02" \
    | json "d['status'] + ' ' + d['adcode']['district']") || fail "/v1/reverse 请求失败"
[ "$district" = "ok 110105" ] || fail "/v1/reverse 结果不对：$district"
echo "✓ /v1/reverse"

if [ -n "$expect_version" ]; then
    version=$(curl -sf "$base/openapi.json" | json "d['info']['version']") || fail "/openapi.json 请求失败"
    [ "$version" = "$expect_version" ] || fail "镜像内版本 $version，期望 $expect_version"
    echo "✓ 版本 $version"
fi

uid=$(docker exec "$name" id -u)
[ "$uid" = "10001" ] || fail "容器应以 uid 10001 运行，实际 $uid"
docker exec "$name" test -s /app/LICENSE -a -s /app/NOTICE -a -s /app/data/README.md \
    || fail "镜像缺少 LICENSE / NOTICE / data/README.md（数据许可声明）"
echo "✓ 非 root 运行，许可文件齐全"
docker rm -f "$name" >/dev/null

# ---- 2. API Key + 在线编辑 + 数据卷 ----
keygen=$(docker run --rm "$image" cngeocoder keygen --name smoke --role admin 2>/dev/null) \
    || fail "cngeocoder keygen 执行失败"
key=$(sed -n 's/^key: //p' <<<"$keygen")
entry=$(sed -n 's/^GEOCODER_API_KEYS 条目: //p' <<<"$keygen")
[ -n "$key" ] && [ -n "$entry" ] || fail "keygen 输出格式不符：$keygen"

# 新建的命名卷继承镜像内 /data 的属主（UID 10001）；把内置数据文件复制进去作为可写数据
docker volume create "$volume" >/dev/null
# shellcheck disable=SC2016  # \${WORKERS} 由容器内的 sh 展开
docker run -d --name "$name" -p "127.0.0.1:${port}:8000" -v "$volume:/data" \
    -e GEOCODER_API_KEYS="$entry" -e GEOCODER_EDITABLE=1 -e GEOCODER_DB=/data/geocoder.db \
    "$image" sh -c 'cp /app/build/geocoder.db /data/ && exec cngeocoder serve --host 0.0.0.0 --port 8000 --workers ${WORKERS}' \
    >/dev/null
wait_ready
auth=(-H "Authorization: Bearer $key")

code=$(curl -s -o /dev/null -w '%{http_code}' --get --data-urlencode "address=北京市朝阳区" "$base/v1/geocode")
[ "$code" = "401" ] || fail "配置密钥后匿名请求应返回 401，实际 $code"
role=$(curl -sf "${auth[@]}" "$base/v1/auth/whoami" | json "d['role']") || fail "/v1/auth/whoami 请求失败"
[ "$role" = "admin" ] || fail "密钥角色应为 admin，实际 $role"
echo "✓ 鉴权：匿名 401，密钥角色 $role，/health 公开"

curl -sf "$base/admin" | grep -qi "<html" || fail "/admin 管理界面页面缺失（static/*.html 未打包）"
echo "✓ /admin 管理界面"

name_new="冒烟测试大厦$$"
curl -sf "${auth[@]}" -H "Content-Type: application/json" "$base/v1/admin/places" \
    -d "{\"kind\":\"poi\",\"name\":\"$name_new\",\"address\":\"北京市朝阳区建国门外大街\",\"location\":\"116.4551,39.9087\",\"coordsys\":\"gcj02\"}" \
    >/dev/null || fail "admin 新增要素失败"
found=""
for _ in $(seq 1 10); do  # 其他 worker 约 1 秒内看到修改
    found=$(curl -sf "${auth[@]}" --get --data-urlencode "address=北京市朝阳区$name_new" "$base/v1/geocode" \
        | json "(d['results'][0].get('matched') or {}).get('name', '')") || true
    [ "$found" = "$name_new" ] && break
    sleep 1
done
[ "$found" = "$name_new" ] || fail "新增的要素查询不到（实际匹配：$found）"
owner=$(docker exec "$name" stat -c %u /data/geocoder.db)
[ "$owner" = "10001" ] || fail "数据卷上的数据文件属主应为 10001，实际 $owner"
echo "✓ 在线编辑：新增要素可查到，数据卷可写"

tools=$(curl -sf "${auth[@]}" -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
    "$base/mcp" -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}' | json "len(d['result']['tools'])") \
    || fail "/mcp tools/list 请求失败"
[ "$tools" -gt 0 ] || fail "/mcp 没有返回工具"
echo "✓ MCP：admin 可用 $tools 个工具"

echo "冒烟测试通过：${image}"
