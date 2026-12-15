#!/usr/bin/env bash
# 镜像冒烟测试：启动容器，检查健康检查、正向/逆向接口、版本号、许可文件和非 root 运行。
# CI（.github/workflows/ci.yml）与发布（release.yml）在 amd64、arm64 两种机器上各跑一遍。
#
# 用法：scripts/docker_smoke.sh <镜像> [期望版本号]
set -euo pipefail

image=${1:?用法: scripts/docker_smoke.sh <镜像> [期望版本号]}
expect_version=${2:-}
port=${SMOKE_PORT:-18000}
name="cngeocoder-smoke-$$"
base="http://127.0.0.1:${port}"

cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; }
trap cleanup EXIT

fail() {
    echo "✗ $*" >&2
    docker logs "$name" 2>&1 | tail -50 >&2 || true
    exit 1
}

# 从标准输入读 JSON，按 Python 表达式取值（d 为解析后的对象）
json() { python3 -c "import json,sys; d=json.load(sys.stdin); print($1)"; }

echo "镜像 ${image}（$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")）"
docker run -d --name "$name" -p "127.0.0.1:${port}:8000" "$image" >/dev/null

for _ in $(seq 1 60); do
    curl -sf "$base/health" >/dev/null 2>&1 && break
    sleep 1
done
curl -sf "$base/health" >/dev/null || fail "60 秒内 /health 未就绪"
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

echo "冒烟测试通过：${image}"
