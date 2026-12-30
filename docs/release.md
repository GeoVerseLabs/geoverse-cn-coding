# 镜像发布

推送 `vX.Y.Z` tag 后，`.github/workflows/release.yml` 自动完成：

1. **校验**：tag 与 `src/cngeocoder/__init__.py` 的版本号一致，CHANGELOG 有该版本小节（含日期），docker-compose、README 里的镜像 tag 已更新；跑 lint、测试和评测卡口。
2. **分架构构建**：amd64 在 `ubuntu-24.04`、arm64 在 `ubuntu-24.04-arm` 原生机器上构建，冒烟测试（`scripts/docker_smoke.sh`）通过后推送 `X.Y.Z-amd64`、`X.Y.Z-arm64`。
3. **发布**：合并成多架构镜像并打 `X.Y.Z`、`X.Y`、`latest`；配置了国内仓库时原样同步过去并逐个比对 digest；创建 GitHub Release（附拉取地址）；更新 Docker Hub 页面（内容来自 `docs/dockerhub.md`）。

预发布版（`vX.Y.Z-rc.1` 这类 tag）只打 `X.Y.Z-rc.1`，不动 `X.Y`、`latest` 和 Docker Hub 页面，GitHub Release 标为 pre-release。

## 一次性配置

### Docker Hub

1. 确认命名空间。镜像名默认 `geoverse/cngeocoder`；如果 `geoverse` 不归你们所有，换成自己的命名空间，并在 GitHub 设置仓库变量 `DOCKERHUB_IMAGE`（如 `geoverselabs/cngeocoder`），同时把 README、`docker-compose.yml`、`docs/dockerhub.md`、`Makefile` 里的 `geoverse/cngeocoder` 一并改掉。
2. 在该命名空间下手动建一个**公开**仓库 `cngeocoder`（首次推送自动创建的仓库可能按账号默认设置变成私有）。
3. 用对该仓库有管理员权限的账号创建 Personal Access Token：Account settings → Personal access tokens，权限选 **Read, Write, Delete**。推送镜像只需要 Read, Write；更新仓库页面说明需要 Delete。

### 国内镜像仓库（可选，建议配置）

2024 年中起，国内大部分 Docker Hub 加速器已停止服务，国内用户通常拉不到 Docker Hub，所以建议同时推一份到国内仓库。以阿里云容器镜像服务 ACR 个人版为例：

1. 在 ACR 控制台创建命名空间和**公开**仓库 `cngeocoder`，地域任选（下文以杭州为例）；
2. 在“访问凭证”里设置固定密码；登录用户名是阿里云账号全名（或 RAM 用户名）；
3. 仓库地址形如 `registry.cn-hangzhou.aliyuncs.com/<命名空间>/cngeocoder`。

华为云 SWR、腾讯云 TCR 等同理，只需要仓库地址和登录凭据。流水线只用标准的 registry 接口，不绑定具体厂商。

### GitHub 仓库设置

Settings → Secrets and variables → Actions：

| 类型 | 名称 | 内容 | 必需 |
|---|---|---|---|
| Variables | `DOCKERHUB_USERNAME` | Docker Hub 用户名 | 是 |
| Secrets | `DOCKERHUB_TOKEN` | 上面创建的 Personal Access Token | 是 |
| Variables | `DOCKERHUB_IMAGE` | Docker Hub 仓库，默认 `geoverse/cngeocoder` | 否 |
| Variables | `CN_IMAGE` | 国内仓库地址，如 `registry.cn-hangzhou.aliyuncs.com/<命名空间>/cngeocoder`；不设置则跳过同步 | 否 |
| Variables | `CN_REGISTRY_USERNAME` | 国内仓库登录用户名 | 设置了 `CN_IMAGE` 时必需 |
| Secrets | `CN_REGISTRY_PASSWORD` | 国内仓库登录密码 | 设置了 `CN_IMAGE` 时必需 |

缺少必需配置时，流水线在第一步就会失败并列出缺了哪些。

## 每次发布

1. 在发布分支上：
   - 改 `src/cngeocoder/__init__.py` 的 `__version__`；
   - CHANGELOG 把“未发布”下的条目整理成 `## [X.Y.Z] - YYYY-MM-DD`，`SCHEMA_VERSION` 有变化时注明需要重新建库；
   - `docker-compose.yml` 的默认 tag（`${CNGEOCODER_TAG:-X.Y.Z}`）和 README 里的镜像示例改成新版本；
   - 运行时依赖有变化时执行 `make lock`；
   - `make release-check` 通过（CI 也会检查）。
2. PR 合并到 `main` 后，在 `main` 上打 tag 并推送：

   ```bash
   git tag -a vX.Y.Z -m vX.Y.Z
   git push origin vX.Y.Z
   ```

3. 在 Actions 页面查看 Release 流水线；完成后验证：

   ```bash
   docker buildx imagetools inspect geoverse/cngeocoder:X.Y.Z   # 应列出 linux/amd64 与 linux/arm64
   docker run --rm -p 8000:8000 geoverse/cngeocoder:X.Y.Z
   ```

某一步失败（如凭据配错、国内仓库网络抖动）时，修好后在 Actions 页面 **Re-run failed jobs** 即可，每一步都可重复执行。

## 依赖与基础镜像升级

- **Python 依赖**：`requirements.txt` 和 `requirements-sources.txt`（另含一键导入公开数据要用的 pyarrow）由 `make lock` 生成（需要 `pip install uv`），锁定 Python 3.12 / Linux 环境下的全部传递依赖并带哈希；amd64 与 arm64 解析结果相同。Dependabot 每周会对它提升级 PR，CI 会用它构建镜像并在两种架构上冒烟测试。
- **基础镜像**：Dependabot 不会更新 Dockerfile 里 `ARG BASE_IMAGE` 的 digest，需要手动升级。建议每月一次，或基础镜像有安全更新时：

  ```bash
  docker buildx imagetools inspect python:3.12-slim-trixie | grep -m1 Digest
  ```

  把新 digest 填进 Dockerfile 的 `ARG BASE_IMAGE`，走 PR 让 CI 验证，再发一个补丁版本。升级 Python 小版本（如 3.13）时，同时改 `Makefile` 里 `make lock` 的 `--python-version`（两处）并重新生成两份锁定文件。
- **pyarrow**：镜像里删掉了它用不到的组件（见 Dockerfile），升级大版本后先在本地构建镜像，用 `cngeocoder import --region 盐田区` 实际下载一次；冒烟测试不访问外网，只检查组件能加载。

## 撤回有问题的版本

已发布的 `X.Y.Z` 不要覆盖，修复后发 `X.Y.(Z+1)`。需要立即让 `latest`、`X.Y` 退回上一版时：

```bash
docker buildx imagetools create -t geoverse/cngeocoder:latest -t geoverse/cngeocoder:X.Y geoverse/cngeocoder:<上一版>
```

国内仓库同样执行一遍。

## 设计说明

| 做法 | 原因 |
|---|---|
| arm64 在原生 arm 机器上构建 | QEMU 模拟构建慢一个数量级（同一台 x86 机器上实测：原生构建 amd64 约 20 秒，QEMU 模拟构建 arm64 约 200 秒）；原生机器上的冒烟测试也更可信。公开仓库可免费使用 GitHub 的 arm64 机器 |
| 先冒烟测试再推送 | 推送的镜像与测过的镜像命中同一份构建缓存，未通过测试的镜像不会出现在仓库里 |
| Docker manifest 格式、不附带 provenance / SBOM attestation | buildx 默认附带的 attestation 会把镜像变成带 `unknown/unknown` 条目的 OCI index，旧版 Docker（信创环境常见的 18.09 系列）和老版本 Harbor 识别不好 |
| 单架构 tag | 方便在任意机器上导出指定架构的离线包（`docker pull geoverse/cngeocoder:X.Y.Z-arm64 && docker save ...`），也给不支持多架构清单的客户端用 |
| 国内仓库原样复制并比对 digest | 不重新构建，保证两边是同一份镜像 |
| 基础镜像固定 digest、依赖锁定并校验哈希 | 同一个版本任何时候重建结果一致；PyPI 国内镜像源的文件与 PyPI 相同，哈希同样能校验通过 |
