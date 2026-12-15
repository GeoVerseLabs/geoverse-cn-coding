# 更新日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。数据文件表结构变化（`SCHEMA_VERSION`）需要重新建库，会单独注明。

## [未发布]

## [0.1.1] - 2026-12-15

首次发布 Docker 镜像。数据文件 `SCHEMA_VERSION` 未变，0.1.0 建的数据文件可以继续使用。

### 新增
- 发布流水线 `.github/workflows/release.yml`：推送 `vX.Y.Z` tag 后，在 amd64、arm64 原生机器上分别构建并冒烟测试，发布多架构镜像到 Docker Hub（`X.Y.Z`、`X.Y`、`latest` 和单架构 `X.Y.Z-amd64` / `X.Y.Z-arm64`），可选同步到国内镜像仓库，并创建 GitHub Release。配置方法见 `docs/release.md`。
- `scripts/release_check.py` 校验版本号、CHANGELOG、docker-compose、README 是否一致；`scripts/docker_smoke.sh` 做镜像冒烟测试。
- CI 在 amd64、arm64 两种机器上构建镜像并跑冒烟测试。

### 变更
- 镜像依赖按 `requirements.txt` 锁定版本并校验哈希，基础镜像固定为 `python:3.12-slim-trixie` 的 digest；同一版本重建结果一致。依赖变化后用 `make lock` 重新生成。
- 镜像内附带 `LICENSE`、`NOTICE`，并带 OCI 标签（来源、许可、版本、提交）。
- 镜像以数字 UID 运行（`USER 10001`），兼容 K8s 的 `runAsNonRoot`。
- 版本号只在 `src/cngeocoder/__init__.py` 维护，`pyproject.toml` 动态读取。
- `docker-compose.yml` 默认拉取已发布的镜像，可用 `CNGEOCODER_IMAGE`、`CNGEOCODER_TAG` 指定仓库和版本。
- `pyproject.toml` 补充 keywords、classifiers、项目链接。

### 修复
- README 架构图：子图标题含全角括号导致 GitHub 上 Mermaid 渲染失败，改为 ASCII 子图 id + 带引号的标签。

## [0.1.0] - 2026-10-23

首个版本。数据文件 `SCHEMA_VERSION = 3`。

### 新增

- 地址结构化解析：省 / 市 / 区县 / 乡镇 + 社区、道路、门牌、POI、楼栋单元室；行政区 AC 自动机匹配与层级消歧、同名区县多解释、简称、旧名、民族自治地方、不设区的地级市等国内特性。
- 正向地理编码：门牌精确与插值、POI、道路、交叉口、区划中心点多级候选，置信度与兜底（天地图，配额 + 熔断 + 待审核日志）。
- 逆地理编码：边界点落面 / 周边投票 / 最近中心点，最近门牌、道路与方位描述。
- WGS84 / GCJ-02 / BD-09 / CGCS2000 坐标转换，接口统一 `coordsys` 参数。
- 口语化与非标准输入：繁体、收寄件口语、城市别称、行政区错别字纠正、子位置、简称生成、按序省略、方位位移与参照物、同名歧义备选、`signals` 说明字段。
- 历史确认结果：`POST /v1/feedback` 回流 + `build --memory` 导入。
- 内置数据：统计用区划代码 2023、国家地名信息库 2025 县级以上增量、1,015 条历史旧名、38,428 个区划中心点（Overture / OSM，ODbL）。
- 数据源脚本：`scripts/sources/areacodes.py`、`scripts/sources/overture.py`（区划点、边界、道路、POI 按范围抽取）。
- 评测：金标准评测与置信度校准指标（`confident_correct`、`confident_wrong`、`negatives_rejected`），CI 卡口。
- 部署：单镜像 Docker、docker compose、FastAPI 接口与 CLI。
