# 更新日志

格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，版本号遵循语义化版本。数据文件表结构变化（`SCHEMA_VERSION`）需要重新建库，会单独注明。

## [未发布]

数据文件 `SCHEMA_VERSION` 仍为 4，**0.2.0 的数据文件可以直接使用和导入数据**。内置的中心点、历史旧名有更新，要用上它们需重新建库一次：`cngeocoder build … --keep`。

### 新增
- 数据导入，用法见 `docs/import.md`：
  - **一键导入公开数据**：选一个或几个城市，自动下载、清洗、写入行政区边界、道路、小区与公共设施、楼宇、商业地点（Overture Maps / OpenStreetMap）。实测深圳市 38 秒，写入约 3.1 万条；
  - **导入自己的文件**：Excel（.xlsx）、CSV、TSV、JSON、JSONL、GeoJSON，可以是地点、道路、边界或确认结果。自动识别编码、表头、列名和坐标系，写入前先检查并列出有问题的行；坐标系判断不了时要求指明，不猜；
  - **乡镇、街道名录更新**：`cngeocoder import --sources divisions` 从统计局 2023 版更新到民政部现行口径，库里的要素、边界、确认结果跟着换编码。乡级编码会变，所以不默认执行；
  - **内网离线导入**：`cngeocoder fetch` 在外网机器上生成数据包，内网导入时不需要联网，也不需要额外依赖；
  - 四个入口：命令行（`sources`、`fetch`、`import`、`datasets`）、管理界面“数据导入”页、管理 API（`/v1/admin/sources`、`/v1/admin/imports/*`、`/v1/admin/datasets`）、6 个 MCP 工具；
  - 导入的数据按数据集管理，可以整体更新、删除，并记录来源、许可和署名；人工改过、删过的要素再次导入时不会被覆盖。
- 服务自动加载被替换的数据文件（约 2~3 秒内），期间照常响应，不用重启；加载失败时继续使用旧数据。
- `cngeocoder build --keep`：重新建库时带上旧文件里导入的数据集、在线编辑、确认结果和更新过的区划。没有加时旧文件备份成 `<输出文件>.bak` 并提示。
- 挂载空的数据卷时自动放入内置数据（`GEOCODER_SEED_DB`，只在允许编辑的服务和命令行导入时生效）。
- 配置项 `GEOCODER_IMPORT_MAX_MB`、`GEOCODER_IMPORT_DIR`。
- `docs/data-sources.md` 重写：全部数据源的许可、坐标系核实、覆盖率、没有采用的来源及原因。

### 变更
- 内置数据：
  - 中心点更新到 Overture 2026-12-16.0，38,428 → 38,961 个，补上 100 个开发区；
  - 历史旧名 1,015 → 995 条，改正约 90 个指错的（增城市原来指到黄埔区、涪陵市指到眉山市）。
- 地址匹配（规则与评测见 `docs/colloquial.md`）：
  - 名称按开头比对，相似但不是同一处的（天瑞工业园 / 森瑞工业园、深圳湾一号 / 深圳湾）不再给高置信度，`signals.partial_match` 标明；**“腾讯大厦”这类省略写法因此从可直接采用变为需确认**；
  - 同名的道路、门牌、交叉口分布在多处，又没有写明区县或位置时，降为需确认并返回备选；
  - 开发区按所属城市识别，“高新区”“工业园区”不再落到别的省；与正式区县合署的对到那个区县；
  - 镇、乡、街道、地区办事处互换着写时视为同一处；写明的乡镇与命中地点相距 10 公里以上时降为需确认；
  - 北京、深圳、苏州、长春真实数据留出评测（2,900 个名称、2.6 万次查询）：可直接采用且正确 89.3%，可直接采用但错误 0.22%。
- 只有部分地区有边界时，其余地区的逆地理仍按周边要素推断行政区。
- 镜像默认带一键导入要用的 pyarrow，下载多 34 MB；不需要时用 `--build-arg WITH_SOURCES=0` 构建。服务本身没有新增必需依赖。
- `scripts/sources/overture.py` 移除：中心点改由 `scripts/sources/centroids.py` 生成，边界、道路、地点改用 `cngeocoder import` / `fetch`。
- 性能与 0.2.0 持平。20 万条基准（`scripts/bench.py --n 200000`，各两轮平均）：解析 0.09 → 0.09 ms，POI 0.37 → 0.38 ms，门牌 0.28 → 0.26 ms，逆地理 0.14 → 0.13 ms，建库 17 → 18 s，内存峰值 110 → 109 MB。

### 修复
- “萧山市人民路”被切成 萧山 + 市人民路，“密云县”被认成云南的云县，开头写明县市时后面的“城关镇”把地址带到外省。
- 类型列写成行业分类（餐饮、酒店等）时产生非法的要素类型。
- 名称开头恰好是某地简称的地点（玉龙公园）找不到；东莞、中山等不设区的市没有中心点。

## [0.2.0] - 2026-12-28

首个发布 Docker 镜像的版本。数据文件 `SCHEMA_VERSION = 4`（place 表新增 `uid` 列，新增 `change_log`、`review_state` 表），**需要用新版本重新建库**，0.1.0 的数据文件不能直接使用。

### 新增
- 数据管理：管理界面 `/admin`（要素、确认结果、待审核队列、变更记录、地址测试）与管理 API `/v1/admin/*`。`GEOCODER_EDITABLE=1` 时可在线增删改 POI / 门牌 / 道路和确认结果，本进程立即生效，其他 worker 约 1 秒内生效；区划编码与坐标明显矛盾时给出提示。
- 待审核队列：兜底结果（`GEOCODER_REVIEW_LOG`）与业务反馈（`GEOCODER_FEEDBACK_LOG`）可在线审核，通过后写入确认结果。
- 变更记录：每次修改记录操作人与前后内容；`cngeocoder edits export` 导出、`cngeocoder build --edits` 重放（按 uid / key 幂等），在线修改不会因重建丢失。
- 要素稳定标识 `uid`：输入可显式给出，否则按来源与内容生成，同样的输入每次建库不变。
- 鉴权：API Key（`GEOCODER_API_KEYS` / `GEOCODER_API_KEYS_FILE`，支持只存 SHA-256），read / write / admin 三级角色，按调用方限流（`GEOCODER_RATE_LIMIT`、密钥级 `rpm`），错误密钥节流，`/v1/auth/whoami`，`cngeocoder keygen`。
- MCP：`POST /mcp`（Streamable HTTP，无状态）与 `cngeocoder mcp`（stdio），6 个查询工具 + 11 个数据维护工具，按角色开放。
- 鉴权补充：
  - 每个接口声明所需角色并写入 OpenAPI（`x-required-role`），测试逐个检查无遗漏；鉴权先于参数与请求体解析；
  - 数据范围：密钥可限定区划（`regions`），管理界面、管理 API、MCP 统一按范围过滤读取、拦截写入；
  - 兜底权限：密钥可禁止触发兜底（`fallback: false`），配置密钥后匿名调用方不触发兜底；
  - 批量接口按条数计入限流；
  - 密钥文件热加载（约 5 秒），吊销不用重启；
  - 拒绝事件记 WARNING 日志，管理界面显示各密钥被拒次数；
  - `/v1/meta` 只向不限范围的管理员返回服务器文件路径；
  - stdio MCP 可用 `GEOCODER_API_KEY` 按密钥配置确定权限。

#### 镜像发布
- 发布流水线 `.github/workflows/release.yml`：推送 `vX.Y.Z` tag 后，在 amd64、arm64 原生机器上分别构建并冒烟测试，发布多架构镜像到 Docker Hub（`X.Y.Z`、`X.Y`、`latest` 和单架构 `X.Y.Z-amd64` / `X.Y.Z-arm64`），可选同步到国内镜像仓库，并创建 GitHub Release。配置方法见 `docs/release.md`。
- `scripts/release_check.py` 校验版本号、CHANGELOG、docker-compose、README 是否一致；`scripts/docker_smoke.sh` 做镜像冒烟测试。
- CI 在 amd64、arm64 两种机器上构建镜像并跑冒烟测试。

### 变更
- 没有配置 API Key 时行为不变（查询与反馈开放）；配置后默认所有接口都要带密钥（`GEOCODER_ANONYMOUS_ROLE` 可调整）。
- `/v1/feedback` 需要 write 角色；反馈日志增加 `by`（调用方）字段。
- 建库时间约 +12%、数据文件约 +18%（`uid` 列与索引）；查询性能不变。20 万条基准（`scripts/bench.py --n 200000`）：建库 23.4 → 26.3 s，文件 49 → 58 MB，内存峰值 107 → 108 MB；POI 0.53 → 0.53 ms，门牌 0.40 → 0.39 ms，逆地理 0.20 → 0.19 ms。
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
